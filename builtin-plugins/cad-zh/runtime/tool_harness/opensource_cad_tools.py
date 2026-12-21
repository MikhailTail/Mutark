"""Zero-license open-source CAD, ECAD, and CAE/FEA stateful harness for GemCAD.

Provides `OpenSourceCadStatefulSession` and
`build_opensource_cad_customization_spec` so hardware engineers and automated
evaluation harnesses can build, mesh, solve (CalculiX FEA, Ngspice SPICE, KiCad
DRC), render, and cross-export ISO-10303 `.STEP`, `.STL`, `.FCStd`, and
`.kicad_pcb` designs on Linux Cloudtops, XBox Debian/Emerald containers, and
Windows workstations with zero FlexLM / VpnTunnel commercial license seats.

Follows GemCAD's Strict Real-Kernel Rule (`STRICT_REAL_SOLVE = True`):
every geometry, FEA, DRC, and SPICE operation invokes the genuine native kernel
(FreeCAD/OpenCASCADE, CadQuery/Build123d/OCP, OpenSCAD, Gmsh + CalculiX `ccx`,
KiCad `kicad-cli`/`pcbnew`, and Ngspice `ngspice -b`), returning structured
`status="capability_unavailable"` with exact install remediation when a
requested
kernel binary or library is not yet installed on the host.
"""

from __future__ import annotations

import ast
import atexit
import collections
from collections.abc import Callable, Mapping, Sequence
import concurrent.futures
import copy
import ctypes
import dataclasses
import functools
import glob
import hashlib
import importlib
import importlib.util
import inspect
import json
import logging as std_logging
import math
import ntpath
import os
import pathlib
import queue
import re
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import types as py_types
from typing import Any
import urllib.parse
import uuid
import weakref
import zipfile
import zlib

try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  logging = std_logging.getLogger("gemcad.opensource")  # type: ignore[assignment]

# pylint: disable=g-import-not-at-top
try:
  import corp_overlay
except ImportError:
  try:
    import corp_overlay  # type: ignore[no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

try:
  import solidcraft_bridge as _solidcraft_bridge
except ImportError:
  try:
    import solidcraft_bridge as _solidcraft_bridge  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad import solidcraft_bridge as _solidcraft_bridge  # type: ignore[no-redef]
    except ImportError:
      _solidcraft_bridge = None  # type: ignore[assignment]
      try:
        import importlib.util as _sc_importlib_util

        for _sc_path in (
            pathlib.Path(__file__).resolve().parent.parent
            / "gemcad"
            / "solidcraft_bridge.py",
            pathlib.Path(__file__).resolve().parent / "solidcraft_bridge.py",
        ):
          if _sc_path.is_file():
            _sc_spec = _sc_importlib_util.spec_from_file_location(
                "_gemcad_shared_solidcraft_bridge", str(_sc_path)
            )
            if _sc_spec is not None and _sc_spec.loader is not None:
              _sc_mod = _sc_importlib_util.module_from_spec(_sc_spec)
              _sc_spec.loader.exec_module(_sc_mod)
              _solidcraft_bridge = _sc_mod  # type: ignore[assignment]
              break
      except Exception:  # pylint: disable=broad-exception-caught
        _solidcraft_bridge = None  # type: ignore[assignment]

try:
  from cad_checks import fea_trust as _fea_trust
except ImportError:
  try:
    from cad_checks import fea_trust as _fea_trust  # type: ignore[no-redef]
  except ImportError:
    _fea_trust = None  # type: ignore[assignment]

try:
  from cad_checks import occt_env as _occt_env
except ImportError:
  try:
    from cad_checks import occt_env as _occt_env  # type: ignore[no-redef]
  except ImportError:
    _occt_env = None  # type: ignore[assignment]

try:
  from tool_harness import process_liveness as _process_liveness
except ImportError:
  try:
    import process_liveness as _process_liveness  # type: ignore[no-redef]
  except ImportError:
    _process_liveness = None  # type: ignore[assignment]
    try:
      _pl_path = pathlib.Path(__file__).resolve().parent / "process_liveness.py"
      if _pl_path.is_file():
        _pl_spec = importlib.util.spec_from_file_location(
            "_gemcad_shared_process_liveness", str(_pl_path)
        )
        if _pl_spec is not None and _pl_spec.loader is not None:
          _pl_mod = importlib.util.module_from_spec(_pl_spec)
          sys.modules["_gemcad_shared_process_liveness"] = _pl_mod
          _pl_spec.loader.exec_module(_pl_mod)
          _process_liveness = _pl_mod  # type: ignore[assignment]
    except Exception:  # pylint: disable=broad-exception-caught
      _process_liveness = None  # type: ignore[assignment]


def _unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time."""
  if _process_liveness is not None:
    return float(_process_liveness.unbiased_working_clock_s())
  return time.monotonic()


_maker_cots_import_error = ""
try:
  from maker_cots import catalog as _maker_cots_catalog
except ImportError as _maker_google3_exc:
  try:
    from maker_cots import catalog as _maker_cots_catalog  # type: ignore[no-redef]
  except ImportError as _maker_local_exc:
    _maker_cots_catalog = None  # type: ignore[assignment]
    _maker_cots_import_error = (
        f"{type(_maker_local_exc).__name__}: {_maker_local_exc} (google3"
        f" import: {type(_maker_google3_exc).__name__}: {_maker_google3_exc})"
    )
    logging.warning(
        "maker_cots catalog unavailable; COTS maker parts disabled: %s",
        _maker_cots_import_error,
    )


def _load_sibling_opensource_cots(cots_path: pathlib.Path) -> Any:
  """Loads a sibling `opensource_cots.py` file via `spec_from_file_location`."""
  cots_spec = importlib.util.spec_from_file_location(
      "_gemcad_shared_opensource_cots", str(cots_path)
  )
  if cots_spec is None or cots_spec.loader is None:
    raise ImportError(f"Unable to build module spec for {cots_path}") from None
  cots_mod = importlib.util.module_from_spec(cots_spec)
  sys.modules[cots_spec.name] = cots_mod
  try:
    cots_spec.loader.exec_module(cots_mod)
  except Exception:
    sys.modules.pop(cots_spec.name, None)
    raise
  return cots_mod


def _load_opensource_cots_module() -> Any:
  """Loads sibling `opensource_cots.py` across Google3 and portable layouts."""
  cots_path = pathlib.Path(__file__).resolve().parent / "opensource_cots.py"
  is_standard_import = __name__ == "opensource_cad_tools" or __name__.endswith(
      ".opensource_cad_tools"
  )
  if not is_standard_import and cots_path.is_file():
    return _load_sibling_opensource_cots(cots_path)
  try:
    from tool_harness import opensource_cots  # pylint: disable=g-import-not-at-top

    return opensource_cots
  except ImportError:
    pass
  for cots_mod_name in (
      "tool_harness.opensource_cots",
      "tool_harness.opensource_cots",
      "opensource_cots",
  ):
    try:
      return importlib.import_module(cots_mod_name)
    except ImportError:
      continue
  if not cots_path.is_file():
    raise ImportError(
        f"Sibling opensource_cots.py not found at {cots_path}"
    ) from None
  return _load_sibling_opensource_cots(cots_path)


_opensource_cots: Any = _load_opensource_cots_module()
# pylint: enable=g-import-not-at-top

_CALCULIX_WIN_DLL_NOT_FOUND_CODES: tuple[int, ...] = (3221225781, -1073741515)
_DEFAULT_CALCULIX_OMP_THREADS_FALLBACK = 4
_DEFAULT_CALCULIX_MAX_OMP_THREADS = 8


def _resolve_calculix_omp_threads(cpu_count: int | None = None) -> int:
  """Returns a conservative default OMP thread count for CalculiX SPOOLES."""
  detected = os.cpu_count() if cpu_count is None else cpu_count
  if not isinstance(detected, int) or detected <= 0:
    return _DEFAULT_CALCULIX_OMP_THREADS_FALLBACK
  return max(1, min(detected, _DEFAULT_CALCULIX_MAX_OMP_THREADS))


def _build_calculix_subprocess_env(
    ccx_bin: str,
    base_env: Mapping[str, str] | None = None,
    *,
    is_windows: bool | None = None,
    dir_exists_fn: Callable[[str], bool] | None = None,
    cpu_count: int | None = None,
) -> dict[str, str]:
  """Builds environment for `ccx`, scaling OMP threads and Windows DLL PATH."""
  env = dict(os.environ if base_env is None else base_env)
  if not any(k.upper() == "OMP_NUM_THREADS" for k in env):
    env["OMP_NUM_THREADS"] = str(_resolve_calculix_omp_threads(cpu_count))
  win = (os.name == "nt") if is_windows is None else is_windows
  if not win or not ccx_bin:
    return env
  ccx_dir = ntpath.dirname(str(ccx_bin).strip())
  if not ccx_dir:
    return env
  exists_fn = os.path.isdir if dir_exists_fn is None else dir_exists_fn
  parent_dir = ntpath.dirname(ccx_dir)
  grandparent_dir = ntpath.dirname(parent_dir) if parent_dir else ""
  raw_candidates: list[str] = [ccx_dir]
  for cand in (
      ntpath.join(parent_dir, "bin") if parent_dir else "",
      ntpath.join(ccx_dir, "Library", "bin"),
      ntpath.join(parent_dir, "Library", "bin") if parent_dir else "",
      ntpath.join(grandparent_dir, "Library", "bin") if grandparent_dir else "",
  ):
    if cand and exists_fn(cand):
      raw_candidates.append(cand)
  path_key = next((k for k in env if k.upper() == "PATH"), "PATH")
  existing_raw = env.get(path_key, "")
  existing_entries = [e for e in existing_raw.split(";") if e]
  seen = {
      ntpath.normcase(ntpath.normpath(e.strip().strip('"')))
      for e in existing_entries
  }
  prepend: list[str] = []
  for cand in raw_candidates:
    norm = ntpath.normcase(ntpath.normpath(cand))
    if norm not in seen:
      seen.add(norm)
      prepend.append(cand)
  if prepend:
    env[path_key] = ";".join(prepend + existing_entries)
  return env


def _calculix_dll_not_found_remediation(returncode: int | None) -> str:
  """Returns remediation text for Windows 0xC0000135 STATUS_DLL_NOT_FOUND."""
  if returncode not in _CALCULIX_WIN_DLL_NOT_FOUND_CODES:
    return ""
  return (
      " Windows exited with 0xC0000135 (STATUS_DLL_NOT_FOUND): CalculiX"
      " (`ccx.exe`) is missing required runtime DLLs (e.g. libgfortran,"
      " libgomp, libopenblas, spooles, or MinGW/Conda `Library\\bin`)."
      " Reinstall CalculiX with its bundled DLLs or add the"
      " CalculiX/MinGW/Conda `bin` directory to PATH."
  )


try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

STRICT_REAL_SOLVE = True
_CLI_AUDIT_DISK_CACHE_VERSION = 4
_LINUX_GL_LIB_DIRS: tuple[str, ...] = (
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib/aarch64-linux-gnu",
    "/usr/lib64",
    "/usr/lib",
    "/lib/x86_64-linux-gnu",
    "/lib/aarch64-linux-gnu",
    "/lib64",
    "/lib",
)
HEADLESS_CAD_ENV_DEFAULTS: dict[str, str] = {
    "VTK_DEFAULT_OPENGL_WINDOW": "vtkEGLRenderWindow",
    "QT_QPA_PLATFORM": "offscreen",
    "MUJOCO_GL": "osmesa",
    "PYOPENGL_PLATFORM": "osmesa",
    "LIBGL_ALWAYS_SOFTWARE": "1",
    "OPENBLAS_NUM_THREADS": "1",
    "PYTHONSAFEPATH": "1",
}


def _windows_no_window_creationflags() -> int:
  """Returns `CREATE_NO_WINDOW` on Windows and `0` on POSIX."""
  return (
      int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
  )


def _ps_single_quote(value: str) -> str:
  """Single-quotes a literal string for Windows PowerShell."""
  return "'" + value.replace("'", "''") + "'"


_GMSH_GEO_FORBIDDEN_PATH_CHARS = frozenset({'"', "'", ";", "\r", "\n", "\x00"})
_GMSH_GEO_ALLOWED_STEP_EXTS = frozenset({".step", ".stp"})


def _validate_gmsh_geo_merge_path(step_path: str) -> str:
  """Validates a STEP path before interpolation into a Gmsh `.geo` `Merge`.

  Rejects quotes, semicolons, newlines, NUL, ASCII control characters, and
  non-STEP extensions because Gmsh `.geo` scripts support `System` command
  execution and dispatch `Merge` by file extension.

  Args:
    step_path: Path to the STEP file to merge.

  Returns:
    Path normalized with forward slashes suitable for `Merge "<path>";`.

  Raises:
    ValueError: If `step_path` is empty, lacks a `.step`/`.stp` suffix, or
      contains forbidden/control characters.
  """
  raw = str(step_path or "")
  if not raw or any(
      ch in _GMSH_GEO_FORBIDDEN_PATH_CHARS or ord(ch) < 0x20 or ord(ch) == 0x7F
      for ch in raw
  ):
    raise ValueError(
        f"Unsafe STEP path for Gmsh .geo Merge directive: {step_path!r}."
    )
  ext = os.path.splitext(raw)[1].lower()
  if ext not in _GMSH_GEO_ALLOWED_STEP_EXTS:
    raise ValueError(
        f"Unsafe STEP extension for Gmsh .geo Merge directive: {step_path!r}"
        " (expected .step or .stp)."
    )
  return raw.replace("\\", "/")


def _is_windows_apps_path(path_str: str) -> bool:
  """Returns True when `path_str` textually targets a `WindowsApps` path."""
  norm = path_str.replace("/", "\\").lower()
  return "\\windowsapps\\" in norm or norm.endswith("\\windowsapps")


def _is_windows_apps_stub(path_str: str) -> bool:
  """Returns True when `path_str` resolves to a `WindowsApps` stub."""
  if not path_str:
    return False
  if _is_windows_apps_path(path_str):
    return True
  try:
    real_p = os.path.realpath(path_str)
  except (OSError, ValueError):
    return False
  return _is_windows_apps_path(real_p)


def safe_which(
    name: str,
    *,
    path: str | None = None,
    allow_cwd_dirs: Sequence[str] = (),
    skip_windows_apps: bool = False,
    which_fn: Callable[..., str | None] | None = None,
) -> str | None:
  """Finds `name` on `PATH` without allowing Windows CWD binary lookup."""
  finder = shutil.which if which_fn is None else which_fn
  if _solidcraft_bridge is not None:
    return _solidcraft_bridge.safe_which(
        name,
        path=path,
        allow_cwd_dirs=allow_cwd_dirs,
        skip_windows_apps=skip_windows_apps,
        which_fn=finder,
    )
  if not name or not name.strip():
    return None
  if os.name != "nt":
    if path is not None:
      try:
        return finder(name, path=path)
      except TypeError:
        return finder(name)
    return finder(name)

  # Fail-closed Windows fallback if solidcraft_bridge could not be imported:
  # still enforce CWD and WindowsApps filtering.
  def _is_abs_win_entry(p: str) -> bool:
    if len(p) >= 3 and p[0].isalpha() and p[1] == ":" and p[2] in ("\\", "/"):
      return True
    if p.startswith(("\\\\", "//")):
      return True
    if p.startswith("\\"):
      return False
    return os.path is not ntpath and p.startswith("/")

  try:
    raw_cwd = os.getcwd()
    cwd_norms = {
        os.path.normcase(os.path.normpath(os.path.abspath(raw_cwd))),
        os.path.normcase(os.path.normpath(os.path.realpath(raw_cwd))),
    }
  except OSError:
    cwd_norms = set()
  allow_norms = {
      os.path.normcase(os.path.normpath(os.path.abspath(d)))
      for d in allow_cwd_dirs
      if d and d.strip()
  }
  raw_path = os.environ.get("PATH", "") if path is None else path
  filtered: list[str] = []
  for raw_entry in raw_path.split(os.pathsep):
    entry = raw_entry.strip().strip('"')
    if not entry or entry in (".", os.curdir) or not _is_abs_win_entry(entry):
      continue
    if skip_windows_apps and _is_windows_apps_path(entry):
      continue
    norm_e = os.path.normcase(os.path.normpath(os.path.abspath(entry)))
    if norm_e in cwd_norms and norm_e not in allow_norms:
      continue
    filtered.append(entry)
  if not filtered:
    return None
  try:
    hit = finder(name, path=os.pathsep.join(filtered))
  except TypeError:
    hit = finder(name)
  if not hit:
    return None
  if skip_windows_apps and _is_windows_apps_stub(hit):
    return None
  if not _is_abs_win_entry(hit):
    if not allow_norms:
      return None
    try:
      hit_abs = os.path.abspath(hit)
    except OSError:
      return None
    if (
        os.path.normcase(os.path.normpath(os.path.dirname(hit_abs)))
        not in allow_norms
    ):
      return None
    return hit
  try:
    hit_abs = os.path.abspath(hit)
  except OSError:
    return None
  hit_lex_dir = os.path.normcase(os.path.normpath(os.path.dirname(hit_abs)))
  try:
    resolved_hit = os.path.realpath(hit)
  except (OSError, ValueError):
    resolved_hit = hit_abs
  hit_real_dir = os.path.normcase(
      os.path.normpath(os.path.dirname(resolved_hit))
  )
  if (
      hit_lex_dir in cwd_norms or hit_real_dir in cwd_norms
  ) and hit_lex_dir not in allow_norms:
    return None
  return hit


def _which_non_windows_apps(name: str) -> str | None:
  """Finds `name` on `PATH`, skipping CWD on Windows and `WindowsApps` stubs."""
  return safe_which(name, skip_windows_apps=True)


def _is_gemcad_cad_venv_python(py_path: str) -> bool:
  """Returns True when `py_path` belongs to an ABI-isolated GemCAD CAD venv."""
  norm = py_path.replace("\\", "/").lower()
  return any(
      tag in norm
      for tag in (
          "gemcad/venv",
          "gemcad_cad_venv",
          "cad-venv",
          "gemcad_opensource_venv",
      )
  )


def _default_python_fallback() -> str:
  """Returns an OS-appropriate fallback Python binary (skipping Store stubs)."""
  if sys.executable and not _is_windows_apps_stub(sys.executable):
    return sys.executable
  if os.name == "nt":
    for py_name in ("python", "python3"):
      found = _which_non_windows_apps(py_name)
      if found:
        return found
    discovered = _discover_venv_python_candidates()
    if discovered:
      return discovered[0]
    py_launcher = _which_non_windows_apps("py")
    if py_launcher:
      return py_launcher
    raw_py = safe_which("python")
    if raw_py and _is_windows_apps_stub(raw_py):
      return "py"
    return "python"
  for py_name in ("python3", "python"):
    found = safe_which(py_name)
    if found:
      return found
  return "/usr/bin/python3"


def _format_recommended_python_invocation(py_exec: str) -> str:
  """Formats a safe-path Python CLI invocation for the active OS."""
  if os.name == "nt":
    return f"$env:PYTHONSAFEPATH='1'; & {_ps_single_quote(py_exec)}"
  return f"PYTHONSAFEPATH=1 {py_exec}"


def _safe_user_home_dir() -> str:
  """Returns home dir via `Path.home()`, falling back to `expanduser`."""
  try:
    return str(pathlib.Path.home())
  except (NotImplementedError, RuntimeError):
    return os.path.expanduser("~")


def _natural_version_sort_key(
    path_str: str,
) -> tuple[tuple[int, int | str], ...]:
  """Sort key ordering numeric version segments naturally (e.g. 10.0 > 9.0)."""
  parts = re.split(r"(\d+)", path_str)
  return tuple(
      (0, int(tok)) if tok.isdigit() else (1, tok.lower())
      for tok in parts
      if tok
  )


def _windows_root_dirs() -> tuple[str, str, str, str]:
  """Returns `(local_app, user_profile, prog_files, prog_files_x86)`."""
  user_profile_env = os.environ.get("USERPROFILE", "").strip()
  user_profile = user_profile_env or _safe_user_home_dir()
  local_app = os.environ.get("LOCALAPPDATA", "").strip()
  if not local_app and user_profile_env:
    local_app = os.path.join(user_profile_env, "AppData", "Local")
  prog_files = (
      os.environ.get("ProgramFiles", "").strip()
      or os.environ.get("PROGRAMFILES", "").strip()
      or r"C:\Program Files"
  )
  prog_files_x86 = (
      os.environ.get("ProgramFiles(x86)", "").strip()
      or os.environ.get("PROGRAMFILES(X86)", "").strip()
      or r"C:\Program Files (x86)"
  )
  return (local_app, user_profile, prog_files, prog_files_x86)


def _has_linux_shared_lib(sonames: Sequence[str]) -> bool:
  """Checks Linux library dirs and LD_LIBRARY_PATH in <1 ms without spawning."""
  ld_dirs = [
      p.strip()
      for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep)
      if p.strip()
  ]
  for lib_dir in (*ld_dirs, *_LINUX_GL_LIB_DIRS):
    for soname in sonames:
      if os.path.isfile(os.path.join(lib_dir, soname)):
        return True
  return False


def detect_headless_gl_backends() -> dict[str, bool]:
  """Probes whether headless EGL and OSMesa libraries exist on Linux hosts."""
  if os.name == "nt" or sys.platform == "darwin":
    return {"egl": False, "osmesa": False}
  return {
      "egl": _has_linux_shared_lib(("libEGL.so.1", "libEGL.so")),
      "osmesa": _has_linux_shared_lib(
          ("libOSMesa.so.8", "libOSMesa.so.6", "libOSMesa.so")
      ),
  }


def resolve_headless_cad_env_defaults(
    gl_backends: Mapping[str, bool] | None = None,
) -> dict[str, str]:
  """Resolves safe offscreen GL/VTK/MuJoCo env defaults for this host."""
  if os.name == "nt":
    return {
        "OPENBLAS_NUM_THREADS": "1",
        "PYTHONSAFEPATH": "1",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
  defaults = dict(HEADLESS_CAD_ENV_DEFAULTS)
  if sys.platform == "darwin":
    return defaults
  backends = (
      dict(gl_backends)
      if gl_backends is not None
      else detect_headless_gl_backends()
  )
  has_egl = bool(backends.get("egl"))
  has_osmesa = bool(backends.get("osmesa"))
  if not has_osmesa:
    # Zero-sudo Linux Cloudtops ship libEGL without libOSMesa; MUJOCO_GL=osmesa
    # crashes `import mujoco` and vtkOSOpenGLRenderWindow segfaults.
    defaults["MUJOCO_GL"] = "egl"
    defaults["PYOPENGL_PLATFORM"] = "egl"
  if not has_egl and has_osmesa:
    defaults["VTK_DEFAULT_OPENGL_WINDOW"] = "vtkOSOpenGLRenderWindow"
  return defaults


GDM_PINNED_PYTHON_STACK: dict[str, str] = {
    "cadquery-ocp": "7.9.3.1.1",
    "build123d": "0.12.0",
    "bd_warehouse": "0.4.0",
    "cadquery": "2.8.0",
    "mujoco": "3.14.0",
    "coacd": "1.0.14",
    "manifold3d": "3.5.4",
    "trimesh": "5.1.1",
    "pyvista": "0.49.0",
    "ezdxf": "1.4.4",
    "numpy": "2.2.6",
    "scipy": "1.15.3",
    "matplotlib": "3.10.9",
    "shapely": "2.1.2",
    "kiutils": "1.4.8",
    "skidl": "2.0.1",
    "kinparse": "1.2.3",
}
_PINNED_PIP_SPEC = "pip==26.3.1"
_REMEDIATION_CORE_PACKAGES: tuple[str, ...] = (
    "build123d",
    "cadquery-ocp",
    "ezdxf",
    "trimesh",
    "manifold3d",
    "scipy",
    "numpy",
    "matplotlib",
    "shapely",
)
SUPPORTED_CONTINUUM_ELEMENTS: frozenset[str] = frozenset({
    "C3D4",
    "C3D10",
    "C3D8",
    "C3D8R",
    "C3D8I",
    "C3D20",
    "C3D20R",
    "C3D6",
    "C3D15",
})
BBOX_FACE_AXES: dict[str, tuple[int, str, float]] = {
    "x_min": (0, "min", -1.0),
    "x_max": (0, "max", 1.0),
    "y_min": (1, "min", -1.0),
    "y_max": (1, "max", 1.0),
    "z_min": (2, "min", -1.0),
    "z_max": (2, "max", 1.0),
}
_FLOAT_TOKEN_RE = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eEdD][+-]?\d+)?")
DEFAULT_NGSPICE_WATCHDOG_S = 300.0
DEFAULT_NGSPICE_TIMEOUT_S = 120.0
DEFAULT_INTERFERENCE_AUDIT_BUDGET_S = 25.0
DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S = 240.0
DEFAULT_CADQUERY_SYNC_WAIT_S = 45.0
MIN_CADQUERY_SYNC_WAIT_S = 0.05
MIN_CADQUERY_AUTO_ASYNC_TIMEOUT_S = 5.0
MAX_CADQUERY_CALLER_SYNC_WAIT_S = 60.0
MAX_CADQUERY_POLL_TIMEOUT_EXTENSION_S = 3600.0
_CADQUERY_LOW_BUDGET_WARN_S = 30.0
_MAX_CADQUERY_ASYNC_JOBS = 24
_MAX_REPORTED_FAILED_JOB_IDS = _MAX_CADQUERY_ASYNC_JOBS * 4
DEFAULT_TOOL_WATCHDOG_S = 600.0
DEFAULT_KICAD_STAGE_TIMEOUT_S = 600.0
MIN_KICAD_STAGE_TIMEOUT_S = 30.0
MAX_KICAD_STAGE_TIMEOUT_S = 1800.0
_SVG_HLR_MAX_FACES = 1500
_MAX_IS_VALID_SOLIDS = 25
_MAX_IS_VALID_FACES = 2000
_SOLVER_TIMEOUT_LOG_TAIL_CHARS = 2000
_CAPABILITIES_AUDIT_TTL_S = 60.0
_CAPABILITIES_AUDIT_CACHE: dict[
    tuple[Any, ...], tuple[float, dict[str, Any]]
] = {}
_CAPABILITIES_AUDIT_LOCK = threading.Lock()
_SAFE_SESSION_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_PY_EXCEPTION_LINE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|StopIteration|"
    r"KeyboardInterrupt)(?:\s*:\s*.*)?$"
)
_PY_WARNING_LINE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*Warning\s*:\s*.+")
_SOLVER_ERROR_LINE_RE = re.compile(
    r"(?i)(?:\*ERROR\b|\bFATAL\b|\bERROR\s*:|\berror\s*:|\bCannot\s+|\bFailed\s+to\s+)"
)
_NGSPICE_GENERIC_FATAL_RE = re.compile(
    r"^(?:ERROR\s*:\s*)?fatal\s+error\s+in\s+ngspice\b.*$",
    re.IGNORECASE,
)
_NGSPICE_NOISE_LINE_RE = re.compile(
    r"^(?:note\s*:|circuit\s*:|ngspice\s+stopped\s+due\s+to\s+error\b|"
    r"doing\s+analysis\b|initial\s+transient\s+solution\b)",
    re.IGNORECASE,
)
_NGSPICE_ERROR_ON_LINE_RE = re.compile(
    r"\berror\s+on\s+line\s+\d+\b",
    re.IGNORECASE,
)
_NGSPICE_SPECIFIC_ERROR_RE = re.compile(
    r"(?:\berror\s+on\s+line\s+\d+\b|\btimestep\s+too\s+small\b|"
    r"\bsingular\s+matrix\b|\bmatrix\s+is\s+singular\b|"
    r"\bunknown\s+subckt\b|\bno\s+convergence\b|\bconvergence\s+failed\b|"
    r"\bgmin\s+stepping\s+failed\b|\bsource\s+stepping\s+failed\b|"
    r"\bdoAnalyses\s*:|\bfatal\s+error\b|"
    r"\bcould\s+not\s+find\s+a\s+valid\s+modelname\b|"
    r"\bunable\s+to\s+find\s+definition\s+of\s+model\b|"
    r"\bno\s+such\s+(?:function|vector|device|model)\b|"
    r"\bunknown\s+parameter\b|\bunrecognized\s+parameter\b|"
    r"\bundefined\s+number\b)",
    re.IGNORECASE,
)
_NGSPICE_SECONDARY_ERROR_RE = re.compile(
    r"(?:^\s*error\s*:|\bsimulation\(s\)\s+aborted\b|\bcircuit\s+not\s+parsed\b)",
    re.IGNORECASE,
)
_TRACEBACK_FILE_LINE_RE = re.compile(
    r'^\s*File\s+"([^"]+)",\s*line\s+(\d+)(?:,\s*in\s+([^\s]+))?'
)
_IGNORED_STDERR_NOISE_PREFIXES: tuple[str, ...] = (
    "blender quit",
    "saved session recovery",
    "info:",
    "fra:",
    "read prefs:",
    "read blend:",
    "color management:",
    "alsa lib ",
    "best solution and residuals are in the frd file",
    "the increment is reattempted",
)
_NUMPY_MODULE: Any = None
_NUMPY_CHECKED: bool = False
_PIL_IMAGE_MODULE: Any = None
_PIL_IMAGE_CHECKED: bool = False

_DISTINCT_PART_PALETTE_RGB: tuple[tuple[int, int, int], ...] = (
    (78, 134, 198),  # steel blue
    (214, 96, 77),  # terracotta
    (67, 162, 168),  # teal
    (222, 168, 56),  # warm amber
    (122, 168, 92),  # sage green
    (156, 117, 186),  # muted violet
    (110, 122, 136),  # slate gray
    (224, 130, 82),  # copper orange
)

_STEP_PREDEFINED_COLOURS_RGB: dict[str, tuple[int, int, int]] = {
    "red": (220, 48, 48),
    "green": (48, 185, 72),
    "blue": (52, 112, 224),
    "yellow": (235, 205, 45),
    "magenta": (205, 58, 185),
    "cyan": (45, 195, 215),
    "white": (245, 245, 245),
    "black": (28, 30, 34),
}
_STEP_ENTITY_LINE_RE = re.compile(
    r"#(\d+)\s*=\s*([A-Z0-9_]+)\s*\((.*)\)\s*;", re.DOTALL
)
_STEP_REF_RE = re.compile(r"#(\d+)")
_EXPORT_ARTIFACT_EXTS: frozenset[str] = frozenset({
    ".step",
    ".stp",
    ".stl",
    ".dxf",
    ".svg",
    ".pdf",
    ".png",
    ".gif",
    ".mp4",
    ".obj",
    ".glb",
    ".gltf",
    ".blend",
    ".py",
})


def _try_import_numpy() -> Any:
  """Returns the `numpy` module if available in the active runtime, else None."""
  global _NUMPY_MODULE, _NUMPY_CHECKED
  if not _NUMPY_CHECKED:
    _NUMPY_CHECKED = True
    try:
      _NUMPY_MODULE = importlib.import_module("numpy")
    except ImportError:
      _NUMPY_MODULE = None
  return _NUMPY_MODULE


def _try_import_pil_image() -> Any:
  """Returns `PIL.Image` if Pillow is available in the active runtime."""
  global _PIL_IMAGE_MODULE, _PIL_IMAGE_CHECKED
  if not _PIL_IMAGE_CHECKED:
    _PIL_IMAGE_CHECKED = True
    try:
      _PIL_IMAGE_MODULE = importlib.import_module("PIL.Image")
    except ImportError:
      _PIL_IMAGE_MODULE = None
  return _PIL_IMAGE_MODULE


def _normalize_rgb_triplet(raw: Any) -> tuple[int, int, int] | None:
  """Normalizes an RGB/RGBA tuple, list, or CAD Color object to `(r, g, b)` 0..255."""
  if raw is None:
    return None
  vals: list[Any] | None = None
  if isinstance(raw, (list, tuple)) and len(raw) >= 3:
    vals = list(raw[:3])
  elif hasattr(raw, "to_tuple") and callable(raw.to_tuple):
    try:
      tup = raw.to_tuple()
      if isinstance(tup, (list, tuple)) and len(tup) >= 3:
        vals = list(tup[:3])
    except Exception:  # pylint: disable=broad-exception-caught
      vals = None
  elif hasattr(raw, "wrapped"):
    w = getattr(raw, "wrapped", None)
    if w is not None:
      if hasattr(w, "GetRGB") and callable(w.GetRGB):
        try:
          w = w.GetRGB()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
      if all(callable(getattr(w, fn, None)) for fn in ("Red", "Green", "Blue")):
        try:
          vals = [float(w.Red()), float(w.Green()), float(w.Blue())]
        except Exception:  # pylint: disable=broad-exception-caught
          vals = None
  elif isinstance(raw, str):
    s = raw.strip()
    if s.startswith("#") and len(s) in (4, 7):
      if len(s) == 4:
        s = f"#{s[1]*2}{s[2]*2}{s[3]*2}"
      try:
        return (int(s[1:3], 16), int(s[3:5], 16), int(s[5:7], 16))
      except ValueError:
        return None
  if not vals or len(vals) < 3:
    return None
  try:
    nums = [float(v) for v in vals[:3]]
  except (TypeError, ValueError):
    return None
  if any(not math.isfinite(x) for x in nums):
    return None
  all_ints = all(
      isinstance(v, int) and not isinstance(v, bool) for v in vals[:3]
  )
  if not all_ints and max(nums) <= 1.0 and min(nums) >= 0.0:
    nums = [x * 255.0 for x in nums]
  return (
      max(0, min(255, int(round(nums[0])))),
      max(0, min(255, int(round(nums[1])))),
      max(0, min(255, int(round(nums[2])))),
  )


def _parse_background_rgb(
    background_color: str = "",
    *,
    default_white: bool = False,
) -> tuple[int, int, int] | None:
  """Parses a background color name/hex/CSV string into `(r, g, b)` 0..255 or None."""
  raw = str(background_color or "").strip().lower()
  if not raw:
    return (255, 255, 255) if default_white else None
  if raw in ("studio", "dark", "default", "cyclorama"):
    return None
  if raw in ("white", "#fff", "#ffffff", "slide", "slides"):
    return (255, 255, 255)
  if raw in ("black", "#000", "#000000"):
    return (0, 0, 0)
  if raw in ("gray", "grey", "light_gray", "light_grey"):
    return (235, 238, 242)
  if raw.startswith("#"):
    return _normalize_rgb_triplet(raw)
  if "," in raw:
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) >= 3:
      try:
        parsed_vals: list[float | int] = [
            float(p) if "." in p else int(p) for p in parts[:3]
        ]
        return _normalize_rgb_triplet(parsed_vals)
      except ValueError:
        return None
  return None


def _parse_step_ascii_colors(step_text: str) -> list[dict[str, Any]]:
  """Extracts per-solid RGB colors from ISO-10303-21 STEP `STYLED_ITEM`/`COLOUR_RGB` text."""
  if not step_text or "DATA;" not in step_text:
    return []
  data_part = step_text.split("DATA;", 1)[1]
  if "ENDSEC;" in data_part:
    data_part = data_part.split("ENDSEC;", 1)[0]

  entities: dict[int, tuple[str, str]] = {}
  ordered_solids: list[tuple[int, str, str]] = []
  for raw_stmt in data_part.split(";"):
    stmt = raw_stmt.strip()
    if not stmt or not stmt.startswith("#"):
      continue
    m = _STEP_ENTITY_LINE_RE.match(stmt + ";")
    if not m:
      continue
    eid = int(m.group(1))
    ename = m.group(2).upper()
    eargs = m.group(3)
    entities[eid] = (ename, eargs)
    if ename in (
        "MANIFOLD_SOLID_BREP",
        "BREP_WITH_VOIDS",
        "FACETED_BREP",
    ):
      lbl_m = re.match(r"\s*'([^']*)'", eargs)
      lbl = lbl_m.group(1).strip() if lbl_m else ""
      ordered_solids.append((eid, lbl, eargs))

  color_cache: dict[int, tuple[int, int, int] | None] = {}

  def _resolve_color_eid(
      eid: int, depth: int = 0
  ) -> tuple[int, int, int] | None:
    if depth > 12:
      return None
    if eid in color_cache:
      return color_cache[eid]
    ent = entities.get(eid)
    if ent is None:
      return None
    ename, eargs = ent
    res: tuple[int, int, int] | None = None
    if ename == "COLOUR_RGB":
      nums = _FLOAT_TOKEN_RE.findall(re.sub(r"'[^']*'", "", eargs))
      if len(nums) >= 3:
        res = _normalize_rgb_triplet(
            [float(nums[0]), float(nums[1]), float(nums[2])]
        )
    elif ename == "DRAUGHTING_PRE_DEFINED_COLOUR":
      m_col = re.search(r"'([^']+)'", eargs)
      if m_col:
        res = _STEP_PREDEFINED_COLOURS_RGB.get(m_col.group(1).strip().lower())
    elif ename in (
        "FILL_AREA_STYLE_COLOUR",
        "FILL_AREA_STYLE",
        "SURFACE_STYLE_FILL_AREA",
        "SURFACE_SIDE_STYLE",
        "SURFACE_STYLE_USAGE",
        "PRESENTATION_STYLE_ASSIGNMENT",
        "CURVE_STYLE",
        "DRAUGHTING_PRE_DEFINED_CURVE_FONT",
    ):
      for ref_s in _STEP_REF_RE.findall(eargs):
        res = _resolve_color_eid(int(ref_s), depth + 1)
        if res is not None:
          break
    color_cache[eid] = res
    return res

  styled_target_rgb: dict[int, tuple[int, int, int]] = {}
  fallback_rgb_list: list[tuple[int, int, int]] = []
  for eid, (ename, eargs) in entities.items():
    if ename in ("STYLED_ITEM", "OVER_RIDING_STYLED_ITEM"):
      refs = [int(r) for r in _STEP_REF_RE.findall(eargs)]
      if len(refs) >= 2:
        target_ref = refs[-1]
        for style_ref in refs[:-1]:
          col = _resolve_color_eid(style_ref)
          if col is not None:
            styled_target_rgb.setdefault(target_ref, col)
            break
    elif ename == "COLOUR_RGB":
      col = _resolve_color_eid(eid)
      if col is not None:
        fallback_rgb_list.append(col)

  if ordered_solids:
    results: list[dict[str, Any]] = []
    for idx, (solid_eid, solid_lbl, solid_args) in enumerate(ordered_solids):
      rgb = styled_target_rgb.get(solid_eid)
      if rgb is None:
        # Check CLOSED_SHELL and its ADVANCED_FACEs for face-level STYLED_ITEM.
        shell_refs = [int(r) for r in _STEP_REF_RE.findall(solid_args)]
        for sh_ref in shell_refs:
          if sh_ref in styled_target_rgb:
            rgb = styled_target_rgb[sh_ref]
            break
          sh_ent = entities.get(sh_ref)
          if sh_ent is not None and sh_ent[0] in ("CLOSED_SHELL", "OPEN_SHELL"):
            face_refs = [int(r) for r in _STEP_REF_RE.findall(sh_ent[1])]
            face_votes: dict[tuple[int, int, int], int] = {}
            for f_ref in face_refs:
              fc = styled_target_rgb.get(f_ref)
              if fc is not None:
                face_votes[fc] = face_votes.get(fc, 0) + 1
            if face_votes:
              rgb = max(face_votes.items(), key=lambda kv: kv[1])[0]
              break
      rgb_norm = None
      if rgb is not None:
        rgb_norm = [
            round(rgb[0] / 255.0, 4),
            round(rgb[1] / 255.0, 4),
            round(rgb[2] / 255.0, 4),
        ]
      results.append({
          "index": idx,
          "label": solid_lbl or f"Solid_{idx + 1}",
          "rgb": list(rgb) if rgb is not None else None,
          "rgb_norm": rgb_norm,
          "source": "step_ascii" if rgb is not None else "none",
      })
    return results

  if fallback_rgb_list:
    return [
        {
            "index": idx,
            "label": f"Solid_{idx + 1}",
            "rgb": list(rgb),
            "rgb_norm": [
                round(rgb[0] / 255.0, 4),
                round(rgb[1] / 255.0, 4),
                round(rgb[2] / 255.0, 4),
            ],
            "source": "step_ascii",
        }
        for idx, rgb in enumerate(fallback_rgb_list)
    ]
  return []


def extract_step_solid_colors(
    step_path: str,
    *,
    ocp_python: str = "",
    timeout_s: float = 30.0,
) -> list[dict[str, Any]]:
  """Extracts per-solid RGB colors from a `.STEP`/`.STP` file via OCCT XCAF or ASCII fallback."""
  if not step_path or not os.path.isfile(step_path):
    return []
  step_abs = os.path.abspath(step_path)
  if ocp_python and os.path.isfile(ocp_python):
    xcaf_probe = textwrap.dedent("""\
        import json, sys
        step_p = sys.argv[1]
        out = []
        try:
          from OCP.STEPCAFControl import STEPCAFControl_Reader
          from OCP.TDocStd import TDocStd_Document
          from OCP.TCollection import TCollection_ExtendedString
          from OCP.XCAFApp import XCAFApp_Application
          from OCP.XCAFDoc import (
              XCAFDoc_DocumentTool,
              XCAFDoc_ColorGen,
              XCAFDoc_ColorSurf,
              XCAFDoc_ColorCurv,
          )
          from OCP.TDF import TDF_LabelSequence
          from OCP.Quantity import Quantity_Color
          from OCP.TopExp import TopExp_Explorer
          from OCP.TopAbs import TopAbs_SOLID, TopAbs_FACE
          from OCP.IFSelect import IFSelect_RetDone

          app = XCAFApp_Application.GetApplication_s()
          doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
          app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), doc)
          reader = STEPCAFControl_Reader()
          reader.SetColorMode(True)
          reader.SetNameMode(True)
          if reader.ReadFile(step_p) == IFSelect_RetDone and reader.Transfer(doc):
            shape_tool = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
            color_tool = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
            free_labels = TDF_LabelSequence()
            shape_tool.GetFreeShapes(free_labels)

            def _get_color(shp):
              col = Quantity_Color()
              for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
                try:
                  if color_tool.GetColor(shp, ctype, col):
                    return [
                        max(0, min(255, int(round(col.Red() * 255.0)))),
                        max(0, min(255, int(round(col.Green() * 255.0)))),
                        max(0, min(255, int(round(col.Blue() * 255.0)))),
                    ]
                except Exception:
                  pass
              f_exp = TopExp_Explorer(shp, TopAbs_FACE)
              votes = {}
              f_n = 0
              while f_exp.More() and f_n < 64:
                fc = Quantity_Color()
                for ctype in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
                  try:
                    if color_tool.GetColor(f_exp.Current(), ctype, fc):
                      key = (
                          max(0, min(255, int(round(fc.Red() * 255.0)))),
                          max(0, min(255, int(round(fc.Green() * 255.0)))),
                          max(0, min(255, int(round(fc.Blue() * 255.0)))),
                      )
                      votes[key] = votes.get(key, 0) + 1
                      break
                  except Exception:
                    pass
                f_n += 1
                f_exp.Next()
              if votes:
                return list(max(votes.items(), key=lambda kv: kv[1])[0])
              return None

            idx = 0
            for i in range(1, free_labels.Length() + 1):
              lbl = free_labels.Value(i)
              root_shp = shape_tool.GetShape_s(lbl)
              exp = TopExp_Explorer(root_shp, TopAbs_SOLID)
              while exp.More():
                s_obj = exp.Current()
                rgb = _get_color(s_obj)
                if rgb is None:
                  rgb = _get_color(root_shp)
                out.append({
                    "index": idx,
                    "label": f"Solid_{idx + 1}",
                    "rgb": rgb,
                    "rgb_norm": (
                        [round(rgb[0] / 255.0, 4), round(rgb[1] / 255.0, 4), round(rgb[2] / 255.0, 4)]
                        if rgb is not None
                        else None
                    ),
                    "source": "xcaf" if rgb is not None else "none",
                })
                idx += 1
                exp.Next()
        except Exception:
          out = []
        print(json.dumps(out))
        """)
    try:
      proc = subprocess.run(
          [ocp_python, "-c", xcaf_probe, step_abs],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=_windows_no_window_creationflags(),
          timeout=max(5.0, float(timeout_s)),
          check=False,
      )
      if proc.returncode == 0 and proc.stdout.strip():
        parsed = json.loads(proc.stdout.strip().splitlines()[-1])
        if isinstance(parsed, list) and parsed:
          if any(isinstance(it, dict) and it.get("rgb") for it in parsed):
            return parsed
    except (OSError, subprocess.SubprocessError, ValueError):
      pass

  try:
    step_text = pathlib.Path(step_abs).read_text(
        encoding="utf-8", errors="replace"
    )
  except OSError:
    return []
  return _parse_step_ascii_colors(step_text)


def _collect_export_artifacts(
    explicit_items: Sequence[tuple[str, str]],
    *,
    scan_dir: str = "",
    since_ts: float = 0.0,
    exclude_prefixes: tuple[str, ...] = (
        "_ocp_",
        "_tess_",
        "_step_to_stl_",
        "_anim_frame_",
    ),
) -> list[dict[str, Any]]:
  """Collects absolute export artifact entries with format and file size metadata."""
  artifacts: list[dict[str, Any]] = []
  seen: set[str] = set()

  def _add(raw_path: str, role: str) -> None:
    if not raw_path:
      return
    abs_p = os.path.abspath(raw_path)
    if abs_p in seen or not os.path.isfile(abs_p):
      return
    try:
      size_b = int(os.path.getsize(abs_p))
    except OSError:
      return
    ext = os.path.splitext(abs_p)[1].lower().lstrip(".")
    seen.add(abs_p)
    artifacts.append({
        "path": abs_p,
        "filename": os.path.basename(abs_p),
        "format": ext or "unknown",
        "size_bytes": size_b,
        "role": role,
    })

  for raw_p, role in explicit_items:
    _add(raw_p, role)

  if scan_dir and os.path.isdir(scan_dir):
    try:
      entries = sorted(os.listdir(scan_dir))
    except OSError:
      entries = []
    for fname in entries:
      if any(fname.startswith(pref) for pref in exclude_prefixes):
        continue
      ext = os.path.splitext(fname)[1].lower()
      if ext not in _EXPORT_ARTIFACT_EXTS:
        continue
      full_p = os.path.abspath(os.path.join(scan_dir, fname))
      if full_p in seen or not os.path.isfile(full_p):
        continue
      if since_ts > 0.0:
        try:
          if os.path.getmtime(full_p) < since_ts - 1.0:
            continue
        except OSError:
          continue
      _add(full_p, "script_export")

  return artifacts


def _build_animation_frame_schedule(
    keyframe_transforms: Sequence[Mapping[str, Any]] | str | None,
    part_names: Sequence[str],
    *,
    animation_frames: int = 24,
    mode: str = "studio_hero",
    explode_distance_mm: float = 28.0,
) -> list[dict[str, Any]]:
  """Builds a thin per-frame transform + camera schedule for GIF/MP4 animations."""
  parsed_kf: list[Mapping[str, Any]] = []
  if isinstance(keyframe_transforms, str) and keyframe_transforms.strip():
    dec = json.loads(keyframe_transforms.strip())
    if isinstance(dec, list):
      parsed_kf = [it for it in dec if isinstance(it, Mapping)]
    elif isinstance(dec, Mapping):
      parsed_kf = [dec]
  elif isinstance(keyframe_transforms, Sequence) and not isinstance(
      keyframe_transforms, (str, bytes)
  ):
    parsed_kf = [it for it in keyframe_transforms if isinstance(it, Mapping)]

  # Case 1: Explicit per-frame list (`[{"frame": 0, ...}, ...]`).
  is_explicit_frames = bool(parsed_kf) and all(
      (
          "frame" in kf
          or "part_transforms" in kf
          or "camera_azimuth_deg" in kf
          or "azimuth_deg" in kf
      )
      and "part" not in kf
      for kf in parsed_kf
  )
  if is_explicit_frames:
    frames_out: list[dict[str, Any]] = []
    total_n = len(parsed_kf)
    for idx, kf in enumerate(parsed_kf):
      az = float(
          kf.get(
              "camera_azimuth_deg",
              kf.get("azimuth_deg", 38.0 + (360.0 * idx / max(1, total_n))),
          )
      )
      el = float(kf.get("camera_elevation_deg", kf.get("elevation_deg", 28.0)))
      raw_pt = kf.get("part_transforms")
      norm_pt: dict[str, dict[str, list[float]]] = {}
      if isinstance(raw_pt, Mapping):
        for pname, tf in raw_pt.items():
          if isinstance(tf, Mapping):
            tr = (
                tf.get("translate_mm")
                or tf.get("translation_mm")
                or [0.0, 0.0, 0.0]
            )
            rt = (
                tf.get("rotate_deg")
                or tf.get("rotation_deg")
                or [0.0, 0.0, 0.0]
            )
            norm_pt[str(pname)] = {
                "translate_mm": [float(tr[0]), float(tr[1]), float(tr[2])],
                "rotate_deg": [float(rt[0]), float(rt[1]), float(rt[2])],
            }
      frames_out.append({
          "frame_index": idx,
          "camera_azimuth_deg": az,
          "camera_elevation_deg": el,
          "part_transforms": norm_pt,
      })
    return frames_out

  n_frames = max(2, min(180, int(animation_frames or 24)))
  n_parts = len(part_names)
  frames_out = []
  for f_idx in range(n_frames):
    t = f_idx / float(max(1, n_frames - 1)) if n_frames > 1 else 0.0
    az = 38.0 + (360.0 * f_idx / float(n_frames))
    el = 28.0
    part_tfs: dict[str, dict[str, list[float]]] = {}

    if parsed_kf:
      # Simple per-part keyframe specs interpolated smoothly across frames.
      for kf in parsed_kf:
        p_target = str(kf.get("part") or kf.get("name") or "").strip()
        if not p_target and part_names:
          p_target = str(part_names[0])
        if not p_target:
          continue
        f_start = int(kf.get("frame_start", 0))
        f_end = int(kf.get("frame_end", n_frames - 1))
        if f_end <= f_start:
          u = 1.0 if f_idx >= f_start else 0.0
        else:
          u = max(0.0, min(1.0, (f_idx - f_start) / float(f_end - f_start)))
        st_tr = kf.get("start_translate_mm") or [0.0, 0.0, 0.0]
        en_tr = (
            kf.get("end_translate_mm")
            or kf.get("translate_mm")
            or kf.get("translation_mm")
            or [0.0, 0.0, 0.0]
        )
        st_rt = kf.get("start_rotate_deg") or [0.0, 0.0, 0.0]
        en_rt = (
            kf.get("end_rotate_deg")
            or kf.get("rotate_deg")
            or kf.get("rotation_deg")
            or [0.0, 0.0, 0.0]
        )
        part_tfs[p_target] = {
            "translate_mm": [
                float(st_tr[i]) + u * (float(en_tr[i]) - float(st_tr[i]))
                for i in range(3)
            ],
            "rotate_deg": [
                float(st_rt[i]) + u * (float(en_rt[i]) - float(st_rt[i]))
                for i in range(3)
            ],
        }
        if kf.get("camera_azimuth_deg") is not None:
          az = float(kf["camera_azimuth_deg"])
        if kf.get("camera_elevation_deg") is not None:
          el = float(kf["camera_elevation_deg"])
    elif mode == "exploded" and n_parts > 1:
      # Smooth sinusoidal explode & reassemble loop for Google Slides.
      exp_fac = 0.5 * (1.0 - math.cos(2.0 * math.pi * t))
      for p_idx, pname in enumerate(part_names):
        tier_z = (
            (p_idx - (n_parts - 1) * 0.5) * float(explode_distance_mm) * exp_fac
        )
        part_tfs[str(pname)] = {
            "translate_mm": [0.0, 0.0, tier_z],
            "rotate_deg": [0.0, 0.0, 0.0],
        }

    frames_out.append({
        "frame_index": f_idx,
        "camera_azimuth_deg": az,
        "camera_elevation_deg": el,
        "part_transforms": part_tfs,
    })
  return frames_out


def _transform_triangles_3d(
    tris: Sequence[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    *,
    translate_mm: Sequence[float] = (0.0, 0.0, 0.0),
    rotate_deg: Sequence[float] = (0.0, 0.0, 0.0),
    pivot_mm: tuple[float, float, float] = (0.0, 0.0, 0.0),
) -> list[
    tuple[
        tuple[float, float, float],
        tuple[float, float, float],
        tuple[float, float, float],
    ]
]:
  """Applies an XYZ Euler rotation about `pivot_mm` and translation in mm."""
  tx, ty, tz = (
      float(translate_mm[0]),
      float(translate_mm[1]),
      float(translate_mm[2]),
  )
  rx, ry, rz = (
      math.radians(float(rotate_deg[0])),
      math.radians(float(rotate_deg[1])),
      math.radians(float(rotate_deg[2])),
  )
  if (
      abs(tx) < 1e-12
      and abs(ty) < 1e-12
      and abs(tz) < 1e-12
      and abs(rx) < 1e-12
      and abs(ry) < 1e-12
      and abs(rz) < 1e-12
  ):
    return list(tris)
  cx, sx = math.cos(rx), math.sin(rx)
  cy, sy = math.cos(ry), math.sin(ry)
  cz, sz = math.cos(rz), math.sin(rz)
  # R = Rz * Ry * Rx
  r00 = cz * cy
  r01 = cz * sy * sx - sz * cx
  r02 = cz * sy * cx + sz * sx
  r10 = sz * cy
  r11 = sz * sy * sx + cz * cx
  r12 = sz * sy * cx - cz * sx
  r20 = -sy
  r21 = cy * sx
  r22 = cy * cx
  px, py, pz = pivot_mm

  def _xform(pt: tuple[float, float, float]) -> tuple[float, float, float]:
    dx = pt[0] - px
    dy = pt[1] - py
    dz = pt[2] - pz
    return (
        r00 * dx + r01 * dy + r02 * dz + px + tx,
        r10 * dx + r11 * dy + r12 * dz + py + ty,
        r20 * dx + r21 * dy + r22 * dz + pz + tz,
    )

  return [(_xform(p0), _xform(p1), _xform(p2)) for p0, p1, p2 in tris]


def _assemble_animation_from_frames(
    frame_png_paths: Sequence[str],
    output_path: str,
    *,
    output_format: str = "gif",
    fps: int = 12,
    fallback_python: str = "",
) -> dict[str, Any]:
  """Assembles sequential PNG frames into an animated `.gif` or `.mp4`."""
  valid_frames = [
      os.path.abspath(p) for p in frame_png_paths if p and os.path.isfile(p)
  ]
  if not valid_frames:
    return {
        "ok": False,
        "error": "No rendered frame PNGs available to assemble animation.",
    }
  req_fmt = (output_format or "gif").strip().lower()
  eff_fps = max(1, min(60, int(fps or 12)))
  duration_ms = max(20, int(round(1000.0 / float(eff_fps))))
  warnings_out: list[str] = []

  out_abs = os.path.abspath(output_path)
  os.makedirs(os.path.dirname(out_abs), exist_ok=True)
  stem_no_ext = os.path.splitext(out_abs)[0]

  if req_fmt == "mp4":
    mp4_path = f"{stem_no_ext}.mp4"
    ffmpeg_bin = safe_which("ffmpeg")
    if ffmpeg_bin:
      concat_dir = tempfile.mkdtemp(prefix="gemcad_ffmpeg_")
      try:
        for idx, src_f in enumerate(valid_frames):
          shutil.copyfile(
              src_f, os.path.join(concat_dir, f"frame_{idx:04d}.png")
          )
        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-y",
                "-framerate",
                str(eff_fps),
                "-i",
                os.path.join(concat_dir, "frame_%04d.png"),
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-vf",
                "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                mp4_path,
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=_windows_no_window_creationflags(),
            timeout=120.0,
            check=False,
        )
        if (
            proc.returncode == 0
            and os.path.isfile(mp4_path)
            and os.path.getsize(mp4_path) > 0
        ):
          return {
              "ok": True,
              "output_format": "mp4",
              "requested_output_format": "mp4",
              "animation_path": mp4_path,
              "output_mp4_path": mp4_path,
              "output_gif_path": "",
              "frame_count": len(valid_frames),
              "fps": eff_fps,
              "warnings": warnings_out,
          }
        warnings_out.append(
            f"ffmpeg MP4 encode failed (rc={proc.returncode}); fell back"
            " cleanly to animated GIF."
        )
      except (OSError, subprocess.SubprocessError) as exc:
        warnings_out.append(
            f"ffmpeg MP4 encode failed ({exc}); fell back cleanly to animated"
            " GIF."
        )
      finally:
        shutil.rmtree(concat_dir, ignore_errors=True)
    else:
      warnings_out.append(
          "ffmpeg is not installed on this host; fell back cleanly from mp4 to"
          " animated gif."
      )

  gif_path = f"{stem_no_ext}.gif"
  pil_img_mod = _try_import_pil_image()
  if pil_img_mod is not None:
    imgs = []
    try:
      for fp in valid_frames:
        with pil_img_mod.open(fp) as im:
          imgs.append(im.convert("RGB").copy())
      imgs[0].save(
          gif_path,
          format="GIF",
          save_all=True,
          append_images=imgs[1:],
          duration=duration_ms,
          loop=0,
          optimize=False,
      )
    finally:
      for im in imgs:
        try:
          im.close()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    if os.path.isfile(gif_path) and os.path.getsize(gif_path) > 0:
      return {
          "ok": True,
          "output_format": "gif",
          "requested_output_format": req_fmt,
          "animation_path": gif_path,
          "output_gif_path": gif_path,
          "output_mp4_path": "",
          "frame_count": len(valid_frames),
          "fps": eff_fps,
          "warnings": warnings_out,
      }

  if fallback_python and os.path.isfile(fallback_python):
    gif_script = (
        "import json, sys\n"
        "from PIL import Image\n"
        "frames = json.loads(sys.argv[1])\n"
        "out_p = sys.argv[2]\n"
        "dur = int(sys.argv[3])\n"
        "imgs = [Image.open(p).convert('RGB') for p in frames]\n"
        "imgs[0].save(out_p, format='GIF', save_all=True,"
        " append_images=imgs[1:], duration=dur, loop=0, optimize=False)\n"
    )
    try:
      proc = subprocess.run(
          [
              fallback_python,
              "-c",
              gif_script,
              json.dumps(valid_frames),
              gif_path,
              str(duration_ms),
          ],
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=_windows_no_window_creationflags(),
          timeout=60.0,
          check=False,
      )
      if (
          proc.returncode == 0
          and os.path.isfile(gif_path)
          and os.path.getsize(gif_path) > 0
      ):
        return {
            "ok": True,
            "output_format": "gif",
            "requested_output_format": req_fmt,
            "animation_path": gif_path,
            "output_gif_path": gif_path,
            "output_mp4_path": "",
            "frame_count": len(valid_frames),
            "fps": eff_fps,
            "warnings": warnings_out,
        }
    except (OSError, subprocess.SubprocessError):
      pass

  return {
      "ok": False,
      "error": (
          "Pillow (`PIL`) is required to assemble animated GIFs; install"
          " `pillow` in the CAD venv."
      ),
      "warnings": warnings_out,
  }


def _resolve_explicit_gemcad_data_dir() -> str:
  """Returns configured plugin data dir outside `PLUGIN_ROOT`, or ''."""
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    val = os.environ.get(env_key, "").strip()
    if not val:
      continue
    expanded = os.path.abspath(os.path.expanduser(val))
    if not _path_is_inside_plugin_root(expanded):
      return expanded
  return ""


def _resolve_gemcad_data_root() -> str:
  """Resolves writable GemCAD data root for plugin data and OS conventions."""
  explicit = _resolve_explicit_gemcad_data_dir()
  if explicit:
    return explicit
  if os.name == "nt":
    local_app, _, _, _ = _windows_root_dirs()
    if local_app:
      return os.path.abspath(os.path.join(local_app, "gemcad"))
  return os.path.abspath(
      os.path.join(_safe_user_home_dir(), ".cache", "gemcad")
  )


def _resolve_cli_audit_cache_path() -> str:
  """Resolves disk cache path for binary-mtime-keyed CLI capability probes."""
  env_p = os.environ.get("GEMCAD_CLI_AUDIT_CACHE_PATH", "").strip()
  if env_p.lower() in ("0", "false", "off", "none", "disable", "disabled"):
    return ""
  if env_p:
    return os.path.abspath(os.path.expanduser(env_p))
  explicit_data = _resolve_explicit_gemcad_data_dir()
  if explicit_data:
    return os.path.join(explicit_data, "cli_audit_cache.json")
  test_tmp = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmp:
    return os.path.join(test_tmp, "gemcad_cli_audit_cache.json")
  return os.path.join(_resolve_gemcad_data_root(), "cli_audit_cache.json")


def clear_capabilities_audit_cache(include_disk: bool = True) -> None:
  """Clears the in-memory (and optional disk) `os_cad_capabilities_audit` cache."""
  with _CAPABILITIES_AUDIT_LOCK:
    _CAPABILITIES_AUDIT_CACHE.clear()
    if include_disk:
      cache_p = _resolve_cli_audit_cache_path()
      if cache_p and os.path.isfile(cache_p):
        try:
          os.remove(cache_p)
        except OSError:
          pass


def _resolve_persistent_session_dir(session_id: str = "default") -> str:
  """Returns deterministic sessions dir honoring plugin data and OS dirs."""
  explicit_root = os.environ.get("GEMCAD_OPENSOURCE_SESSIONS_DIR", "").strip()
  if explicit_root:
    base_root = os.path.abspath(os.path.expanduser(explicit_root))
  else:
    uid_raw = (
        str(os.getuid())
        if hasattr(os, "getuid")
        else (os.environ.get("USERNAME") or os.environ.get("USER") or "default")
    )
    uid_tag = _SAFE_SESSION_ID_RE.sub("_", uid_raw).strip("_") or "default"
    explicit_data = _resolve_explicit_gemcad_data_dir()
    test_tmpdir = os.environ.get("TEST_TMPDIR", "").strip()
    if not explicit_data and test_tmpdir:
      base_root = os.path.abspath(
          os.path.join(test_tmpdir, f"gemcad_opensource_sessions_{uid_tag}")
      )
    else:
      cache_sessions = os.path.join(
          explicit_data or _resolve_gemcad_data_root(), "sessions"
      )
      use_cache = False
      try:
        os.makedirs(cache_sessions, exist_ok=True)
        use_cache = os.access(cache_sessions, os.W_OK)
      except OSError:
        use_cache = False
      if use_cache:
        base_root = cache_sessions
      elif os.name != "nt" and os.path.isdir("/tmp"):
        base_root = os.path.abspath(
            os.path.join("/tmp", f"gemcad_opensource_sessions_{uid_tag}")
        )
      else:
        base_root = os.path.abspath(
            os.path.join(
                tempfile.gettempdir(), f"gemcad_opensource_sessions_{uid_tag}"
            )
        )
  safe_leaf = _SAFE_SESSION_ID_RE.sub("_", session_id.strip())[:64] or "default"
  full_dir = os.path.join(base_root, safe_leaf)
  os.makedirs(full_dir, exist_ok=True)
  return full_dir


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  raw = os.environ.get("GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS", "").strip()
  if raw:
    try:
      val = int(float(raw))
      if val > 0:
        return val
    except ValueError:
      pass
  return default


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 1.0
) -> float | None:
  """Parses optional positive timeout_s, returning None for unbounded runs."""
  if (
      raw is None
      or isinstance(raw, bool)
      or (isinstance(raw, str) and not raw.strip())
  ):
    return None
  try:
    val = float(raw)
  except (TypeError, ValueError):
    return None
  if not math.isfinite(val) or val <= 0:
    return None
  return max(minimum_s, val)


def _resolve_tool_watchdog(
    timeout_s: Any, default_s: float = DEFAULT_TOOL_WATCHDOG_S
) -> float:
  """Resolves explicit `timeout_s > 0` or falls back to `default_s` safely."""
  parsed = _normalize_optional_timeout(timeout_s)
  if parsed is not None:
    return parsed
  env_raw = os.environ.get("GEMCAD_DEFAULT_SUBPROCESS_WATCHDOG_S", "").strip()
  if env_raw:
    env_parsed = _normalize_optional_timeout(env_raw)
    if env_parsed is not None:
      return env_parsed
  return float(default_s)


def _resolve_cadquery_sync_wait_s(
    raw: Any = None,
    eff_timeout_s: float = DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S,
    env_var: str = "GEMCAD_CADQUERY_SYNC_WAIT_S",
) -> float | None:
  """Resolves sync wait before handing long open-source CAD jobs to job_id."""
  sync_s: float | None = DEFAULT_CADQUERY_SYNC_WAIT_S
  explicit_caller_sync = False
  env_cands = [os.environ.get(env_var, "").strip()]
  if env_var != "GEMCAD_CADQUERY_SYNC_WAIT_S":
    env_cands.append(os.environ.get("GEMCAD_CADQUERY_SYNC_WAIT_S", "").strip())
  for idx, cand in enumerate((raw, *env_cands)):
    if cand is None:
      continue
    if isinstance(cand, bool):
      if not cand:
        return None
      continue
    if isinstance(cand, str):
      low = cand.strip().lower()
      if not low:
        continue
      if low in ("0", "none", "off", "false", "disabled"):
        return None
    try:
      val = float(cand)
    except (TypeError, ValueError):
      continue
    if not math.isfinite(val):
      continue
    if val <= 0.0:
      return None
    clamped = max(MIN_CADQUERY_SYNC_WAIT_S, val)
    if idx == 0:
      sync_s = min(MAX_CADQUERY_CALLER_SYNC_WAIT_S, clamped)
      explicit_caller_sync = True
    else:
      sync_s = clamped
    break
  if sync_s is None:
    return None
  budget = float(eff_timeout_s)
  if budget <= 0.0:
    return None
  if explicit_caller_sync:
    if sync_s < budget:
      return sync_s
    if budget <= MIN_CADQUERY_AUTO_ASYNC_TIMEOUT_S:
      return None
    headroom_s = min(20.0, budget * 0.5)
    return max(MIN_CADQUERY_SYNC_WAIT_S, round(budget - headroom_s, 2))
  if budget <= MIN_CADQUERY_AUTO_ASYNC_TIMEOUT_S:
    return None
  headroom_s = min(20.0, budget * 0.5)
  max_sync_s = max(MIN_CADQUERY_SYNC_WAIT_S, round(budget - headroom_s, 2))
  return min(sync_s, max_sync_s)


def _resolve_kicad_stage_timeout(
    timeout_s: Any,
    default_s: float = DEFAULT_KICAD_STAGE_TIMEOUT_S,
    min_s: float = MIN_KICAD_STAGE_TIMEOUT_S,
    max_s: float = MAX_KICAD_STAGE_TIMEOUT_S,
) -> float:
  """Resolves KiCad per-stage timeout (default 600s, clamped to 30..1800s)."""
  raw_timeout = _resolve_tool_watchdog(timeout_s, default_s=default_s)
  return max(float(min_s), min(float(max_s), float(raw_timeout)))


def _resolve_ngspice_timeout(
    timeout_s: Any,
    default_s: float = DEFAULT_NGSPICE_TIMEOUT_S,
) -> float:
  """Resolves Ngspice batch timeout (default 120s, expandable via `timeout_s`).

  Honors an explicit positive `timeout_s` first, then the
  `GEMCAD_NGSPICE_DEFAULT_TIMEOUT_S` environment variable, and otherwise falls
  back to `default_s` (120.0s) so non-convergent transient simulations cannot
  hang indefinitely.

  Args:
    timeout_s: Caller-supplied timeout in seconds, or `None` for the default.
    default_s: Default bounded timeout in seconds when neither `timeout_s` nor
      `GEMCAD_NGSPICE_DEFAULT_TIMEOUT_S` specifies a positive value.

  Returns:
    Positive timeout in seconds.
  """
  parsed = _normalize_optional_timeout(timeout_s)
  if parsed is not None:
    return parsed
  env_raw = os.environ.get("GEMCAD_NGSPICE_DEFAULT_TIMEOUT_S", "").strip()
  if env_raw:
    env_parsed = _normalize_optional_timeout(env_raw)
    if env_parsed is not None:
      return env_parsed
  return float(default_s)


def _resolve_interference_audit_budget(
    eff_timeout_s: float | None = None,
    default_s: float = DEFAULT_INTERFERENCE_AUDIT_BUDGET_S,
) -> float | None:
  """Resolves wall-clock budget in seconds for OCCT interference auditing.

  Honors `GEMCAD_INTERFERENCE_AUDIT_BUDGET_S` when set (`none`/`off`/negative
  disables the budget and returns `None`), otherwise bounds the audit to
  `min(30.0, max(10.0, 0.25 * eff_timeout_s))` (or `default_s` when
  `eff_timeout_s` is `None`).

  Args:
    eff_timeout_s: Effective tool timeout in seconds, or `None` when unset.
    default_s: Fallback budget in seconds when `eff_timeout_s` is `None`.

  Returns:
    Non-negative budget in seconds, or `None` when explicitly disabled via env.
  """
  env_raw = os.environ.get("GEMCAD_INTERFERENCE_AUDIT_BUDGET_S", "").strip()
  if env_raw:
    if env_raw.lower() in ("none", "off", "unbounded", "inf", "infinity"):
      return None
    try:
      env_val = float(env_raw)
      if math.isfinite(env_val):
        return None if env_val < 0.0 else env_val
    except ValueError:
      pass
  if eff_timeout_s is not None and not isinstance(eff_timeout_s, bool):
    try:
      to_val = float(eff_timeout_s)
      if math.isfinite(to_val) and to_val > 0.0:
        return min(30.0, max(10.0, 0.25 * to_val))
    except (TypeError, ValueError):
      pass
  return float(default_s)


def _extract_ngspice_error_detail(
    stderr: str,
    stdout: str = "",
    log_text: str = "",
    max_len: int = 400,
) -> str:
  """Extracts actionable SPICE root error lines from Ngspice output streams.

  Filters generic wrapper noise such as `ERROR: fatal error in ngspice, exit(1)`
  so top-level errors surface the underlying syntax, model, convergence, or
  matrix failure.

  Args:
    stderr: Subprocess stderr text.
    stdout: Subprocess stdout text.
    log_text: Full or excerpted Ngspice `-o` log file text.
    max_len: Maximum character length of the returned summary string.

  Returns:
    Concise error summary string, or empty string if only generic noise exists.
  """
  specific: list[str] = []
  secondary: list[str] = []
  seen: set[str] = set()

  def _append_unique(bucket: list[str], item: str) -> None:
    norm = re.sub(r"\s+", " ", item).strip()
    if norm and norm not in seen:
      seen.add(norm)
      bucket.append(norm)

  for stream in (stderr or "", log_text or "", stdout or ""):
    lines = stream.splitlines()
    idx = 0
    while idx < len(lines):
      cleaned = lines[idx].strip()
      idx += 1
      if not cleaned or _NGSPICE_GENERIC_FATAL_RE.match(cleaned):
        continue
      if _NGSPICE_NOISE_LINE_RE.match(cleaned):
        continue
      low_c = cleaned.lower()
      if ".cm couldn't be loaded" in low_c or (
          "codemodels" in low_c and "couldn't be loaded" in low_c
      ):
        continue
      if _NGSPICE_SPECIFIC_ERROR_RE.search(cleaned):
        if _NGSPICE_ERROR_ON_LINE_RE.search(cleaned):
          parts = [cleaned]
          attached = 0
          while idx < len(lines) and attached < 2:
            nxt_raw = lines[idx]
            nxt = nxt_raw.strip()
            if not nxt:
              idx += 1
              continue
            if (
                _NGSPICE_GENERIC_FATAL_RE.match(nxt)
                or _NGSPICE_NOISE_LINE_RE.match(nxt)
                or _NGSPICE_ERROR_ON_LINE_RE.search(nxt)
                or _NGSPICE_SECONDARY_ERROR_RE.search(nxt)
            ):
              break
            parts.append(nxt)
            attached += 1
            idx += 1
          _append_unique(specific, "; ".join(parts))
        else:
          _append_unique(specific, cleaned)
      elif _NGSPICE_SECONDARY_ERROR_RE.search(cleaned):
        _append_unique(secondary, cleaned)

  chosen_list = specific[:3] if specific else secondary[:2]
  if not chosen_list:
    return ""
  summary = " | ".join(chosen_list)
  if len(summary) > max_len:
    return summary[: max_len - 3] + "..."
  return summary


def _strip_vtk_noise_lines(text: str) -> str:
  """Removes noisy `VTK not installed` stdout lines emitted by OCP imports."""
  if not text or "vtk not installed" not in text.lower():
    return text
  kept = [
      line
      for line in text.splitlines(keepends=True)
      if line.strip().lower() != "vtk not installed"
  ]
  return "".join(kept)


def _preflight_opensource_python(
    python_code: str,
    *,
    tool_name: str,
    engine: str = "",
    build123d_version: str = "",
) -> dict[str, Any] | None:
  """Runs <1 ms Python syntax validation before subprocess spawn.

  Args:
    python_code: User script source.
    tool_name: MCP tool name being preflighted.
    engine: Resolved CAD engine (unused; kept for caller compatibility).
    build123d_version: Installed `build123d` version (unused; kept for caller
      compatibility).

  Returns:
    A structured `preflight_lint_failed` error dict on syntax error, or `None`
    if the script parses and compiles cleanly.
  """
  del engine, build123d_version
  src = python_code or ""
  try:
    tree = ast.parse(src, filename=f"<{tool_name}>")
    compile(tree, f"<{tool_name}>", "exec")
  except SyntaxError as exc:
    return {
        "status": "error",
        "ok": False,
        "preflight_lint_failed": True,
        "tool": tool_name,
        "error_code": "syntax_error",
        "error": (
            f"Python SyntaxError at line {exc.lineno}, col {exc.offset}:"
            f" {exc.msg}"
        ),
        "remediation": (
            f"Fix Python syntax errors locally before invoking `{tool_name}`."
        ),
    }
  return None


def _compute_solid_stl_deflection(
    solid_diag_mm: float,
    base_lin_def: float,
    *,
    explicit_deflection: float | None = None,
    preview_only: bool = False,
) -> float:
  """Computes per-solid OCCT linear deflection without degrading small parts.

  Args:
    solid_diag_mm: Bounding-box diagonal of the solid in mm.
    base_lin_def: Default fine linear deflection in mm.
    explicit_deflection: Optional caller-specified global deflection in mm;
      overrides auto-scaling when provided.
    preview_only: When True, scales solids larger than 250 mm; otherwise keeps
      deliverable solids crisp up to 500 mm.

  Returns:
    Bounded linear deflection in mm for OCCT incremental meshing.
  """
  if explicit_deflection is not None:
    return float(explicit_deflection)
  base = float(base_lin_def)
  diag = max(0.0, float(solid_diag_mm))
  scale_threshold_mm = 250.0 if preview_only else 500.0
  if diag <= scale_threshold_mm:
    return base
  return min(0.5, max(base, diag / 2500.0))


def _attach_solver_log_tail_on_timeout(
    timeout_err: dict[str, Any],
    log_paths: Sequence[str],
    *,
    max_chars: int = _SOLVER_TIMEOUT_LOG_TAIL_CHARS,
) -> dict[str, Any]:
  """Attaches the last `max_chars` of existing solver logs to a timeout dict."""
  existing_paths: list[str] = []
  non_empty_entries: list[tuple[str, str]] = []
  for raw_path in log_paths:
    path = str(raw_path or "").strip()
    if not path or not os.path.isfile(path):
      continue
    existing_paths.append(path)
    try:
      text = pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
      continue
    stripped = text.strip()
    if stripped:
      non_empty_entries.append((path, stripped))

  if existing_paths:
    timeout_err["logfile_path"] = existing_paths[0]
    if len(existing_paths) > 1:
      timeout_err["logfile_paths"] = existing_paths

  if not non_empty_entries:
    return timeout_err

  if len(non_empty_entries) == 1:
    tail = non_empty_entries[0][1][-max_chars:]
  else:
    chunks: list[str] = []
    remaining = max_chars
    remaining_count = len(non_empty_entries)
    for path, text in non_empty_entries:
      header = f"[{os.path.basename(path)}]\n"
      share = max(64, remaining // remaining_count)
      body_budget = max(32, share - len(header) - 2)
      snippet = text[-body_budget:]
      chunk = f"{header}{snippet}"
      chunks.append(chunk)
      remaining = max(0, remaining - len(chunk) - 2)
      remaining_count -= 1
    tail = "\n\n".join(chunks)[-max_chars:]

  timeout_err["log_excerpt"] = tail
  timeout_err["solver_log_tail"] = tail
  return timeout_err


_MAX_CCX_PROGRESS_STA_READ_BYTES = 65536
_CCX_STA_ROW_RE = re.compile(
    r"^\s*(\d+)\s+(\d+)\s+(\d+)(U?)\s+(\d+)\s+"
    r"([+-]?\d+(?:\.\d+)?(?:[eEdD][+-]?\d+)?)\s+"
    r"([+-]?\d+(?:\.\d+)?(?:[eEdD][+-]?\d+)?)\s+"
    r"([+-]?\d+(?:\.\d+)?(?:[eEdD][+-]?\d+)?)\s*$"
)
_CCX_STDOUT_ITER_RE = re.compile(r"(?m)^\s*iteration\s+(\d+)\b")
_CCX_STDOUT_CONTACT_RE = re.compile(
    r"(?m)Number of contact spring elements\s*=\s*(\d+)"
)
_CCX_STDOUT_DISP_RE = re.compile(
    r"(?m)largest increment of disp\s*=\s*"
    r"([+-]?\d+(?:\.\d+)?(?:[eEdD][+-]?\d+)?)"
)
_CCX_STDOUT_RESID_RE = re.compile(
    r"(?m)largest residual force\s*=\s*"
    r"([+-]?\d+(?:\.\d+)?(?:[eEdD][+-]?\d+)?)"
)


def _parse_fortran_float(raw: str) -> float | None:
  """Parses a Fortran-style float (supporting `D`/`d` exponents) safely."""
  try:
    val = float(raw.replace("D", "E").replace("d", "e"))
  except ValueError:
    return None
  return val if math.isfinite(val) else None


def _read_calculix_progress_snapshot(
    sta_path: str = "",
    dat_path: str = "",
    stdout_tail: str = "",
) -> dict[str, Any]:
  """Reads live CalculiX `.sta`/`.dat`/stdout progress for async polling."""
  snap: dict[str, Any] = {}
  clean_sta = str(sta_path or "").strip()
  if clean_sta and os.path.isfile(clean_sta):
    try:
      st_size = os.path.getsize(clean_sta)
      with open(clean_sta, "rb") as fh:
        truncated = st_size > _MAX_CCX_PROGRESS_STA_READ_BYTES
        if truncated:
          fh.seek(st_size - _MAX_CCX_PROGRESS_STA_READ_BYTES)
        raw_bytes = fh.read()
      text = raw_bytes.decode("utf-8", errors="replace")
      lines = text.splitlines()
      if truncated and lines:
        lines = lines[1:]
      completed_incs = 0
      cutbacks = 0
      latest_row: dict[str, Any] | None = None
      non_empty: list[str] = []
      for line in lines:
        stripped = line.strip()
        if not stripped:
          continue
        non_empty.append(line.rstrip())
        m = _CCX_STA_ROW_RE.match(line)
        if not m:
          continue
        is_cutback = bool(m.group(4))
        if is_cutback:
          cutbacks += 1
        else:
          completed_incs += 1
        latest_row = {
            "latest_step": int(m.group(1)),
            "latest_inc": int(m.group(2)),
            "latest_attempt": f"{m.group(3)}{m.group(4)}",
            "latest_cutback": is_cutback,
            "latest_iterations": int(m.group(5)),
        }
        tot_t = _parse_fortran_float(m.group(6))
        step_t = _parse_fortran_float(m.group(7))
        inc_t = _parse_fortran_float(m.group(8))
        if tot_t is not None:
          latest_row["latest_tot_time"] = tot_t
        if step_t is not None:
          latest_row["latest_step_time"] = step_t
        if inc_t is not None:
          latest_row["latest_inc_time"] = inc_t
      if latest_row is not None:
        snap.update(latest_row)
        snap["completed_increments"] = completed_incs
        snap["cutback_attempts"] = cutbacks
      if non_empty:
        snap["sta_tail"] = "\n".join(non_empty[-10:])[-1000:]
    except OSError:
      pass

  clean_dat = str(dat_path or "").strip()
  if clean_dat and os.path.isfile(clean_dat):
    try:
      dat_sz = int(os.path.getsize(clean_dat))
      if dat_sz > 0:
        snap["dat_bytes"] = dat_sz
    except OSError:
      pass

  clean_out = str(stdout_tail or "").strip()
  if clean_out:
    iters = _CCX_STDOUT_ITER_RE.findall(clean_out)
    if iters:
      snap["current_iteration"] = int(iters[-1])
    contacts = _CCX_STDOUT_CONTACT_RE.findall(clean_out)
    if contacts:
      snap["contact_spring_elements"] = int(contacts[-1])
    disps = _CCX_STDOUT_DISP_RE.findall(clean_out)
    if disps:
      disp_val = _parse_fortran_float(disps[-1])
      if disp_val is not None:
        snap["largest_disp_increment"] = disp_val
    resids = _CCX_STDOUT_RESID_RE.findall(clean_out)
    if resids:
      resid_val = _parse_fortran_float(resids[-1])
      if resid_val is not None:
        snap["largest_residual_force"] = resid_val
    out_lines = [ln.rstrip() for ln in clean_out.splitlines() if ln.strip()]
    if out_lines:
      snap["stdout_tail"] = "\n".join(out_lines[-8:])[-600:]
  return snap


def _format_calculix_progress_clause(progress: Mapping[str, Any]) -> str:
  """Formats a compact factual CalculiX progress summary for poll guidance."""
  if not progress:
    return ""
  parts: list[str] = []
  if "latest_step" in progress and "latest_inc" in progress:
    step_str = f"step {progress['latest_step']} inc {progress['latest_inc']}"
    if progress.get("latest_cutback"):
      step_str += f" (attempt {progress.get('latest_attempt')})"
    parts.append(step_str)
  if "latest_step_time" in progress:
    parts.append(f"step_time={progress['latest_step_time']:.4g}")
  if "latest_tot_time" in progress:
    parts.append(f"tot_time={progress['latest_tot_time']:.4g}")
  if "cutback_attempts" in progress:
    parts.append(f"cutbacks={progress['cutback_attempts']}")
  if "current_iteration" in progress:
    parts.append(f"iter={progress['current_iteration']}")
  if "contact_spring_elements" in progress:
    parts.append(f"contact_elems={progress['contact_spring_elements']}")
  if "largest_disp_increment" in progress:
    parts.append(f"disp_inc={progress['largest_disp_increment']:.4g}")
  if not parts:
    return ""
  return " CalculiX solver progress: " + ", ".join(parts) + "."


def _async_tool_meta(tool_name: str) -> tuple[str, str, str]:
  """Returns `(err_prefix, label, poll_prefix)` for an async CAD/FEA tool."""
  if tool_name == "freecad_execute_python":
    return ("freecad", "FreeCAD", "freecad_execute_python(python_code='', ")
  if tool_name == "calculix_gmsh_run_fea":
    return ("calculix", "CalculiX", "calculix_gmsh_run_fea(")
  return ("cadquery", "CadQuery/Build123d", f"{tool_name}(python_code='', ")


_MAX_WORKSPACE_SOURCE_BYTES = 8 * 1024 * 1024


@dataclasses.dataclass(frozen=True)
class _ResolvedWorkspaceInput:
  """Resolved source text, optional file path, and subprocess working dir.

  Attributes:
    text: Resolved source text (either inline or read from `source_path`).
    source_path: Resolved filesystem path when loaded from a workspace file, or
      an empty string for inline inputs.
    working_dir: Subprocess working directory override, or `None` when unset.
  """

  text: str
  source_path: str = ""
  working_dir: str | None = None


def _normalize_raw_path_arg(raw: str) -> str:
  """Strips surrounding quotes and decodes `file://` URIs into a local path."""
  cleaned = raw.strip()
  if (
      len(cleaned) >= 2
      and cleaned[0] == cleaned[-1]
      and cleaned[0] in ("'", '"')
  ):
    cleaned = cleaned[1:-1].strip()
  if cleaned.lower().startswith("file://"):
    parsed = urllib.parse.urlparse(cleaned)
    decoded = urllib.parse.unquote(parsed.path or "")
    netloc = urllib.parse.unquote(parsed.netloc or "")
    if netloc and netloc.lower() != "localhost":
      if len(netloc) == 2 and netloc[1] == ":":
        cleaned = f"{netloc}{decoded}"
      else:
        cleaned = f"//{netloc}{decoded}"
    elif len(decoded) >= 3 and decoded[0] == "/" and decoded[2] == ":":
      cleaned = decoded[1:]
    else:
      cleaned = decoded
  return cleaned


def _invalid_working_dir_error(tool_name: str, raw_wd: str) -> dict[str, Any]:
  """Builds a structured `invalid_working_dir` error with remediation."""
  return {
      "status": "error",
      "ok": False,
      "tool": tool_name,
      "error_code": "invalid_working_dir",
      "error": f"`working_dir` directory not found: {raw_wd!r}.",
      "remediation": (
          "Pass an existing absolute directory path for `working_dir`, or omit"
          " `working_dir` when providing an absolute script/model path (which"
          " automatically defaults to the file's parent directory)."
      ),
  }


_SAFE_SCRATCH_HOME_REL_ROOTS: tuple[tuple[str, ...], ...] = (
    (".gemini", "antigravity", "scratch"),
    (".gemini", "antigravity", "brain"),
    (".gemini", "antigravity", "scratch"),
    (".gemini", "antigravity", "brain"),
)


def _is_strictly_inside_existing_dir(cand_path: str, root_dir: str) -> bool:
  """Returns True when `cand_path` resolves strictly inside existing `root_dir`."""
  if not root_dir or not os.path.isdir(root_dir):
    return False
  try:
    real_root = os.path.normcase(os.path.realpath(root_dir))
    real_cand = os.path.normcase(os.path.realpath(cand_path))
    if real_cand == real_root:
      return False
    return os.path.commonpath([real_root, real_cand]) == real_root
  except (OSError, ValueError):
    return False


def _try_autocreate_safe_scratch_working_dir(
    cand_wd: str,
    *,
    scratch_dir: str,
    include_agent_home_roots: bool = True,
    create: bool = True,
) -> str | None:
  """Validates and optionally creates `cand_wd` inside an existing scratch root.

  Refuses existing files/symlinks, rejects `..` or symlink traversal outside an
  existing root, and never creates top-level scratch roots that do not already
  exist.

  Args:
    cand_wd: Normalized candidate absolute working directory path.
    scratch_dir: Session scratch directory root.
    include_agent_home_roots: When True, also allows already-existing
      `~/.gemini/{antigravity,antigravity}/{scratch,brain}` roots.
    create: When False, validates containment and returns `cand_wd` without
      calling `os.makedirs` (used by preflight / `check_only` checks).

  Returns:
    The validated/created directory path (`cand_wd`), or `None` if `cand_wd` is
    outside all existing safe scratch roots or creation fails.
  """
  if not cand_wd or os.path.lexists(cand_wd):
    return None
  safe_roots: list[str] = []
  if scratch_dir and os.path.isdir(scratch_dir):
    safe_roots.append(scratch_dir)
  if include_agent_home_roots:
    home_dir = os.path.expanduser("~")
    if home_dir and os.path.isabs(home_dir) and os.path.isdir(home_dir):
      for rel_parts in _SAFE_SCRATCH_HOME_REL_ROOTS:
        cand_root = os.path.join(home_dir, *rel_parts)
        if os.path.isdir(cand_root):
          safe_roots.append(cand_root)
  if not any(
      _is_strictly_inside_existing_dir(cand_wd, root) for root in safe_roots
  ):
    return None
  real_cand = os.path.realpath(cand_wd)
  if os.path.lexists(real_cand):
    return None
  if not create:
    return cand_wd
  try:
    os.makedirs(real_cand, exist_ok=True)
  except OSError:
    return None
  return cand_wd if os.path.isdir(cand_wd) else None


def _resolve_workspace_file_input(
    *,
    inline_text: str,
    file_path: str,
    working_dir: str,
    scratch_dir: str,
    tool_name: str,
    inline_param_name: str,
    file_param_name: str,
    allow_empty: bool = False,
    max_bytes: int = _MAX_WORKSPACE_SOURCE_BYTES,
    create_missing_working_dir: bool = True,
) -> tuple[_ResolvedWorkspaceInput | None, dict[str, Any] | None]:
  """Resolves inline text OR workspace file path plus optional `working_dir`.

  Windows- and Linux-safe: expands `~`, normalizes paths via `os.path.abspath`,
  validates directory/file existence and size limits, and defaults `working_dir`
  to the parent directory of `file_path` when `file_path` is provided so
  relative imports, `use`/`include`, and SPICE `.lib`/`.include` resolve
  in-place without copying user workspace files into scratch.

  Args:
    inline_text: Inline script/SCAD/netlist text argument.
    file_path: Optional workspace file path (`script_path`/`scad_path`/etc.).
    working_dir: Optional explicit working directory override.
    scratch_dir: Session scratch directory for relative-path fallback.
    tool_name: Tool name included in structured error payloads.
    inline_param_name: Name of the inline parameter (for error messages).
    file_param_name: Name of the file-path parameter (for error messages).
    allow_empty: When True, permits both `inline_text` and `file_path` to be
      empty (e.g. Blender turnkey mode or CadQuery `inspect_context_path`).
    max_bytes: Maximum source file size in bytes (default 8 MiB).
    create_missing_working_dir: When True (default), creates missing inline-mode
      `working_dir` subdirs inside an existing safe scratch root. Pass False
      during preflight / `check_only` validation to verify containment without
      mutating the filesystem.

  Returns:
    Tuple `(resolved_input, error_payload)`; exactly one is non-None.
  """
  resolved_wd: str | None = None
  raw_wd = _normalize_raw_path_arg(str(working_dir or ""))
  raw_fp = _normalize_raw_path_arg(str(file_path or ""))
  raw_inline = str(inline_text or "")
  can_autocreate_wd = not raw_fp and (allow_empty or bool(raw_inline.strip()))
  exp_wd = os.path.expanduser(raw_wd) if raw_wd else ""
  exp_fp = os.path.expanduser(raw_fp) if raw_fp else ""
  abs_existing_fp = (
      os.path.abspath(exp_fp)
      if (exp_fp and os.path.isabs(exp_fp) and os.path.isfile(exp_fp))
      else ""
  )
  if raw_wd:
    if os.path.isabs(exp_wd):
      cand_wd = os.path.abspath(exp_wd)
      if not os.path.isdir(cand_wd):
        created_wd = None
        if can_autocreate_wd:
          created_wd = _try_autocreate_safe_scratch_working_dir(
              cand_wd,
              scratch_dir=scratch_dir,
              include_agent_home_roots=True,
              create=create_missing_working_dir,
          )
        if created_wd is None:
          return None, _invalid_working_dir_error(tool_name, raw_wd)
        cand_wd = created_wd
      resolved_wd = cand_wd
    else:
      wd_candidates: list[str] = []
      if abs_existing_fp:
        wd_candidates.append(
            os.path.abspath(
                os.path.join(os.path.dirname(abs_existing_fp), exp_wd)
            )
        )
      wd_candidates.append(os.path.abspath(os.path.join(scratch_dir, exp_wd)))
      wd_candidates.append(os.path.abspath(exp_wd))
      resolved_wd = next((p for p in wd_candidates if os.path.isdir(p)), None)
      if resolved_wd is None and can_autocreate_wd:
        cand_rel_wd = os.path.abspath(os.path.join(scratch_dir, exp_wd))
        resolved_wd = _try_autocreate_safe_scratch_working_dir(
            cand_rel_wd,
            scratch_dir=scratch_dir,
            include_agent_home_roots=False,
            create=create_missing_working_dir,
        )
      if resolved_wd is None and not raw_fp:
        return None, _invalid_working_dir_error(tool_name, raw_wd)

  if raw_fp and raw_inline.strip():
    return None, {
        "status": "error",
        "ok": False,
        "tool": tool_name,
        "error_code": "invalid_arguments",
        "error": (
            f"Pass either `{inline_param_name}` or `{file_param_name}`, not"
            " both."
        ),
    }
  if raw_fp:
    cand_paths: list[str] = []
    if os.path.isabs(exp_fp):
      cand_paths.append(os.path.abspath(exp_fp))
    else:
      if resolved_wd:
        cand_paths.append(os.path.abspath(os.path.join(resolved_wd, exp_fp)))
      cand_paths.append(os.path.abspath(os.path.join(scratch_dir, exp_fp)))
      cand_paths.append(os.path.abspath(exp_fp))
    resolved_fp = next((p for p in cand_paths if os.path.isfile(p)), "")
    if not resolved_fp:
      if raw_wd and resolved_wd is None and not os.path.isabs(exp_fp):
        return None, _invalid_working_dir_error(tool_name, raw_wd)
      return None, {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": "file_not_found",
          "error": f"`{file_param_name}` file not found: {raw_fp!r}.",
      }
    if raw_wd and resolved_wd is None:
      fp_rel_wd = os.path.abspath(
          os.path.join(os.path.dirname(resolved_fp), exp_wd)
      )
      if os.path.isdir(fp_rel_wd):
        resolved_wd = fp_rel_wd
      else:
        return None, _invalid_working_dir_error(tool_name, raw_wd)
    try:
      f_size = os.path.getsize(resolved_fp)
    except OSError as exc:
      return None, {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": "file_read_error",
          "error": (
              f"Failed to stat `{file_param_name}` ({resolved_fp!r}): {exc}"
          ),
      }
    if f_size > max_bytes:
      return None, {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": "file_too_large",
          "error": (
              f"`{file_param_name}` ({resolved_fp!r}) is {f_size} bytes,"
              f" exceeding the {max_bytes}-byte source limit."
          ),
      }
    try:
      file_text = pathlib.Path(resolved_fp).read_text(
          encoding="utf-8", errors="replace"
      )
    except OSError as exc:
      return None, {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": "file_read_error",
          "error": (
              f"Failed to read `{file_param_name}` ({resolved_fp!r}): {exc}"
          ),
      }
    eff_wd = resolved_wd or os.path.dirname(resolved_fp)
    if not file_text.strip():
      return None, {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": "invalid_arguments",
          "error": f"`{file_param_name}` ({resolved_fp!r}) is empty.",
      }
    return (
        _ResolvedWorkspaceInput(
            text=file_text,
            source_path=resolved_fp,
            working_dir=eff_wd,
        ),
        None,
    )

  if not allow_empty and not raw_inline.strip():
    return None, {
        "status": "error",
        "ok": False,
        "tool": tool_name,
        "error_code": "invalid_arguments",
        "error": (
            f"Provide either `{inline_param_name}` or `{file_param_name}`."
        ),
    }
  return (
      _ResolvedWorkspaceInput(
          text=raw_inline,
          source_path="",
          working_dir=resolved_wd,
      ),
      None,
  )


def _resolve_safe_output_path(
    raw_path: str,
    *,
    default_name: str,
    scratch_dir: str,
    working_dir: str | None = None,
) -> str:
  """Resolves an explicit or default output path safely.

  Guards against writing artifacts inside CitC workspaces by redirecting to
  `scratch_dir`.

  Args:
    raw_path: Caller-supplied output path (may be empty or relative).
    default_name: Default filename under `scratch_dir` when `raw_path` is empty.
    scratch_dir: Session scratch directory used as fallback and CitC redirect.
    working_dir: Base directory for relative `raw_path`, or `None` to fall back
      to `scratch_dir`.

  Returns:
    Resolved absolute output path outside CitC workspaces.
  """
  raw_clean = str(raw_path or "").strip()
  if not raw_clean:
    return os.path.join(scratch_dir, os.path.basename(default_name))
  expanded = os.path.expanduser(raw_clean)
  if os.path.isabs(expanded):
    resolved = os.path.realpath(expanded)
  else:
    base_dir = working_dir or scratch_dir
    resolved = os.path.realpath(os.path.join(base_dir, expanded))
  if resolved.startswith(("/nonexistent/workspace/", "/Volumes/nonexistent/workspace/")):
    return os.path.join(
        scratch_dir,
        os.path.basename(resolved) or os.path.basename(default_name),
    )
  return resolved


def _normalize_extra_pythonpath(
    extra_pythonpath: Sequence[str] | str | None,
    *,
    base_dir: str = "",
) -> list[str]:
  """Normalizes `extra_pythonpath` (list, JSON list, or `os.pathsep` string).

  Args:
    extra_pythonpath: Sequence of paths, JSON-encoded list, `os.pathsep`-joined
      string, or `None` (returns an empty list).
    base_dir: Optional base directory for resolving relative path entries.

  Returns:
    Deduplicated list of normalized absolute path strings.
  """
  if extra_pythonpath is None:
    return []
  raw_items: list[str] = []
  if isinstance(extra_pythonpath, str):
    stripped = extra_pythonpath.strip()
    if not stripped:
      return []
    if stripped.startswith("["):
      try:
        parsed = json.loads(stripped)
        if isinstance(parsed, list):
          raw_items = [str(item) for item in parsed]
        else:
          raw_items = [stripped]
      except ValueError:
        raw_items = [p for p in stripped.split(os.pathsep) if p.strip()]
    else:
      raw_items = [p for p in stripped.split(os.pathsep) if p.strip()]
  else:
    raw_items = [str(item) for item in extra_pythonpath]

  out: list[str] = []
  seen: set[str] = set()
  for raw in raw_items:
    cleaned = raw.strip()
    if not cleaned:
      continue
    exp = os.path.expanduser(cleaned)
    if not os.path.isabs(exp) and base_dir:
      resolved = os.path.abspath(os.path.join(base_dir, exp))
    else:
      resolved = os.path.abspath(exp)
    norm = os.path.normpath(resolved)
    norm_key = os.path.normcase(norm)
    if norm_key not in seen:
      seen.add(norm_key)
      out.append(norm)
  return out


def _build_pythonpath_entries(
    *,
    script_path: str = "",
    working_dir: str | None = None,
    extra_pythonpath: Sequence[str] | str | None = None,
) -> list[str]:
  """Builds ordered, deduplicated `sys.path` / `PYTHONPATH` entries.

  Args:
    script_path: Optional path to the script being executed; its parent dir is
      prepended when non-empty.
    working_dir: Optional working directory to include and use as base for
      relative `extra_pythonpath` entries, or `None` when unset.
    extra_pythonpath: Optional extra `PYTHONPATH` entries (sequence, JSON list,
      `os.pathsep` string, or `None` for none).

  Returns:
    Ordered, deduplicated list of normalized absolute directory paths.
  """
  entries: list[str] = []
  seen: set[str] = set()

  def _add(p: str) -> None:
    if not p:
      return
    norm = os.path.normpath(os.path.abspath(p))
    norm_key = os.path.normcase(norm)
    if norm_key not in seen:
      seen.add(norm_key)
      entries.append(norm)

  if script_path:
    _add(os.path.dirname(script_path))
  if working_dir:
    _add(working_dir)
  base_for_extra = working_dir or (
      os.path.dirname(script_path) if script_path else ""
  )
  for extra in _normalize_extra_pythonpath(
      extra_pythonpath, base_dir=base_for_extra
  ):
    _add(extra)
  return entries


def _merge_pythonpath_env(
    entries: Sequence[str],
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
  """Returns a minimal `PYTHONPATH` env overlay safe for `_build_headless_cad_env`.

  Never copies ambient `os.environ` (which would clobber
  `_build_headless_cad_env`'s CAD venv `PATH` and re-inject host `PYTHONHOME`).

  Args:
    entries: Ordered `PYTHONPATH` entries to prepend.
    base_env: Optional base environment overlay dict to merge into, or `None` to
      start from an empty overlay.

  Returns:
    A new env overlay dict containing the merged `PYTHONPATH` (or a shallow copy
    of `base_env` when `entries` is empty), or `None` when both `entries` is
    empty and `base_env` is `None`.
  """
  if not entries:
    return dict(base_env) if base_env is not None else None
  merged: dict[str, str] = dict(base_env) if base_env is not None else {}
  existing_raw = merged.get("PYTHONPATH", "")
  existing_parts = [p for p in existing_raw.split(os.pathsep) if p.strip()]
  combined: list[str] = []
  seen: set[str] = set()
  for part in (*entries, *existing_parts):
    part_key = os.path.normcase(part)
    if part_key not in seen:
      seen.add(part_key)
      combined.append(part)
  merged["PYTHONPATH"] = os.pathsep.join(combined)
  return merged


def _detect_kicad_ipc_socket() -> str:
  """Detects an active KiCad 9/10/11 IPC API socket if present."""
  env_sock = os.environ.get("KICAD_API_SOCKET", "").strip()
  if env_sock:
    return env_sock
  if os.name == "nt":
    temp_dir = os.environ.get("TEMP") or tempfile.gettempdir()
    cand = os.path.join(temp_dir, "kicad", "api.sock")
    if os.path.exists(cand):
      return cand
    return ""
  cands: list[str] = []
  tmpdir = os.environ.get("TMPDIR", "").strip()
  if tmpdir:
    cands.append(os.path.join(tmpdir, "kicad", "api.sock"))
  cands.append("/tmp/kicad/api.sock")
  for cand in cands:
    try:
      st = os.stat(cand)
      if stat.S_ISSOCK(st.st_mode):
        return cand
    except OSError:
      continue
  return ""


def extract_subprocess_root_error(
    stderr: str, stdout: str = "", max_len: int = 320
) -> str:
  """Extracts the most informative root exception or solver error line."""
  streams = [stderr or "", stdout or ""]
  candidates_p1: list[str] = []
  candidates_p2: list[str] = []
  candidates_p2w: list[str] = []
  candidates_p3: list[str] = []

  for stream in streams:
    for raw_line in reversed(stream.splitlines()):
      cleaned = raw_line.strip()
      if not cleaned:
        continue
      if set(cleaned) <= {"*", "-", "=", "_"}:
        continue
      low = cleaned.lower()
      if low.startswith(_IGNORED_STDERR_NOISE_PREFIXES):
        continue
      if low.startswith("traceback (most recent call last)") or low.startswith(
          "python: traceback (most recent call last)"
      ):
        continue
      if _PY_EXCEPTION_LINE_RE.match(cleaned):
        if cleaned.startswith("subprocess.CalledProcessError:"):
          candidates_p2.append(cleaned)
          continue
        candidates_p1.append(cleaned)
        break
      if _SOLVER_ERROR_LINE_RE.search(cleaned):
        candidates_p2.append(cleaned)
      elif _PY_WARNING_LINE_RE.match(cleaned):
        candidates_p2w.append(cleaned)
      elif not low.startswith(('file "', '  file "', "^", "~")):
        candidates_p3.append(cleaned)

  chosen = ""
  if candidates_p1:
    chosen = candidates_p1[0]
  elif candidates_p2:
    chosen = candidates_p2[0]
  elif candidates_p2w:
    chosen = candidates_p2w[0]
  elif candidates_p3:
    chosen = candidates_p3[0]
  if len(chosen) > max_len:
    return chosen[: max_len - 3] + "..."
  return chosen


def _extract_blender_traceback_location(stderr: str, stdout: str = "") -> str:
  """Returns concise `file:line` location from the tail of a Blender traceback."""
  preferred = ""
  last_loc = ""
  for stream in (stderr or "", stdout or ""):
    for raw_line in stream.splitlines():
      match = _TRACEBACK_FILE_LINE_RE.match(raw_line)
      if not match:
        continue
      file_name, line_no, func_name = (
          match.group(1),
          match.group(2),
          match.group(3) or "",
      )
      short_name = (
          os.path.basename(file_name) if "/" in file_name else file_name
      )
      loc = (
          f"{short_name}:{line_no} in {func_name}"
          if func_name and func_name != "<module>"
          else f"{short_name}:{line_no}"
      )
      last_loc = loc
      if "<blender_studio_user_code>" in file_name:
        preferred = loc
  return preferred or last_loc


def _format_blender_render_error(
    stderr: str,
    stdout: str,
    exit_code: int,
    output_png_path: str,
) -> str:
  """Builds an actionable Blender failure message with traceback/root detail."""
  base_message = "Blender headless studio render failed."
  detail = extract_subprocess_root_error(stderr=stderr, stdout=stdout)
  if detail:
    tb_loc = _extract_blender_traceback_location(stderr=stderr, stdout=stdout)
    if tb_loc and tb_loc not in detail:
      detail = f"{detail} ({tb_loc})"
    detail_lower = detail.lower()
    if (
        "use_persistent_data" in detail_lower
        and "cyclesrendersettings" in detail_lower
    ):
      detail = (
          f"{detail} Hint: `use_persistent_data` lives on `scene.render`"
          " (`scene.render.use_persistent_data = True`), not `scene.cycles`"
          " (`CyclesRenderSettings`); guard with"
          " `hasattr(scene.render, 'use_persistent_data')`."
      )
    return format_subprocess_error_message(base_message, detail, "")
  if exit_code == 0:
    return (
        "Blender headless studio render failed: exit_code=0 but output PNG was"
        f" not created at {output_png_path!r}."
    )
  return (
      f"Blender headless studio render failed: exit_code={exit_code} with no"
      " stderr/stdout error output."
  )


def format_subprocess_error_message(
    base_message: str, stderr: str, stdout: str = ""
) -> str:
  """Appends root exception/solver detail from stderr/stdout onto base_message."""
  detail = extract_subprocess_root_error(stderr=stderr, stdout=stdout)
  if not detail:
    return base_message
  stem = base_message.rstrip()
  if stem.endswith("."):
    stem = stem[:-1]
  if detail in stem:
    return base_message
  return f"{stem}: {detail}"


def _octilinear_waypoints_2pt(
    p0: tuple[float, float],
    p1: tuple[float, float],
    start_horizontal: bool | None = None,
) -> list[tuple[float, float]]:
  """Computes 1- or 2-segment 0/45/90-degree octilinear waypoints."""
  x0, y0 = float(p0[0]), float(p0[1])
  x1, y1 = float(p1[0]), float(p1[1])
  dx = x1 - x0
  dy = y1 - y0
  adx = abs(dx)
  ady = abs(dy)
  if adx <= 1e-6 and ady <= 1e-6:
    return [(round(x0, 6), round(y0, 6))]
  if adx <= 1e-6 or ady <= 1e-6 or abs(adx - ady) <= 1e-5:
    return [(round(x0, 6), round(y0, 6)), (round(x1, 6), round(y1, 6))]

  diag = min(adx, ady)
  sx = math.copysign(1.0, dx)
  sy = math.copysign(1.0, dy)
  if start_horizontal is None:
    if adx > ady:
      knee = (x0 + sx * (adx - diag), y0)
    else:
      knee = (x0, y0 + sy * (ady - diag))
  elif start_horizontal:
    if adx >= ady:
      knee = (x0 + sx * (adx - diag), y0)
    else:
      knee = (x1, y1 - sy * diag)
  else:
    if ady >= adx:
      knee = (x0, y0 + sy * (ady - diag))
    else:
      knee = (x1 - sx * diag, y1)
  return [
      (round(x0, 6), round(y0, 6)),
      (round(knee[0], 6), round(knee[1], 6)),
      (round(x1, 6), round(y1, 6)),
  ]


def _merge_collinear_2d(
    pts: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
  """Removes duplicate and collinear interior vertices from a 2D polyline."""
  dedup: list[tuple[float, float]] = []
  for px, py in pts:
    if not dedup or math.hypot(px - dedup[-1][0], py - dedup[-1][1]) > 1e-6:
      dedup.append((float(px), float(py)))
  if len(dedup) <= 2:
    return [(round(x, 6), round(y, 6)) for x, y in dedup]

  merged: list[tuple[float, float]] = [dedup[0]]
  for idx in range(1, len(dedup) - 1):
    ax, ay = merged[-1]
    bx, by = dedup[idx]
    cx, cy = dedup[idx + 1]
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = cx - bx, cy - by
    l1 = math.hypot(v1x, v1y)
    l2 = math.hypot(v2x, v2y)
    if l1 <= 1e-6 or l2 <= 1e-6:
      continue
    cross = abs(v1x * v2y - v1y * v2x)
    dot = v1x * v2x + v1y * v2y
    if cross <= 1e-4 * l1 * l2 and dot > 0:
      continue
    merged.append((bx, by))
  merged.append(dedup[-1])
  return [(round(x, 6), round(y, 6)) for x, y in merged]


def simplify_collinear_and_chamfer_45(
    points: Sequence[Sequence[float]],
    chamfer_mm: float = 0.25,
) -> list[tuple[float, float]]:
  """Collapses grid staircases/collinear splits and chamfers 90-deg corners at 45-deg.

  Args:
    points: Polyline sequence of `(x, y)` coordinates in mm.
    chamfer_mm: Miter setback distance in mm along each leg of 90-deg bends.

  Returns:
    Clean octilinear `(x, y)` waypoint list without micro-staircases.
  """
  raw_pts = [(float(pt[0]), float(pt[1])) for pt in points if len(pt) >= 2]
  pts = _merge_collinear_2d(raw_pts)
  if len(pts) <= 2:
    return pts

  # Collapse runs of >=3 alternating H/V micro-steps (e.g. 0.1 mm staircases).
  step_thresh = max(0.30, abs(float(chamfer_mm)) * 1.25)
  collapsed: list[tuple[float, float]] = []
  idx = 0
  n_pts = len(pts)
  while idx < n_pts - 1:
    run_end = idx
    prev_orient = ""
    dir_x = 0.0
    dir_y = 0.0
    while run_end < n_pts - 1:
      dx = pts[run_end + 1][0] - pts[run_end][0]
      dy = pts[run_end + 1][1] - pts[run_end][1]
      seg_len = math.hypot(dx, dy)
      is_h = abs(dy) <= 1e-4 and abs(dx) > 1e-6
      is_v = abs(dx) <= 1e-4 and abs(dy) > 1e-6
      if seg_len > step_thresh or not (is_h or is_v):
        break
      orient = "H" if is_h else "V"
      if prev_orient and orient == prev_orient:
        break
      if is_h:
        if dir_x != 0.0 and dx * dir_x < 0.0:
          break
        dir_x = math.copysign(1.0, dx)
      else:
        if dir_y != 0.0 and dy * dir_y < 0.0:
          break
        dir_y = math.copysign(1.0, dy)
      prev_orient = orient
      run_end += 1

    if run_end - idx >= 3:
      oct_pts = _octilinear_waypoints_2pt(pts[idx], pts[run_end])
      if collapsed:
        collapsed.extend(oct_pts[1:])
      else:
        collapsed.extend(oct_pts)
      idx = run_end
    else:
      if not collapsed:
        collapsed.append(pts[idx])
      collapsed.append(pts[idx + 1])
      idx += 1

  pts = _merge_collinear_2d(collapsed)
  eff_chamfer = float(chamfer_mm)
  if eff_chamfer <= 1e-6 or len(pts) <= 2:
    return pts

  chamfered: list[tuple[float, float]] = [pts[0]]
  for i in range(1, len(pts) - 1):
    ax, ay = pts[i - 1]
    bx, by = pts[i]
    cx, cy = pts[i + 1]
    v1x, v1y = bx - ax, by - ay
    v2x, v2y = cx - bx, cy - by
    l1 = math.hypot(v1x, v1y)
    l2 = math.hypot(v2x, v2y)
    if l1 <= 1e-5 or l2 <= 1e-5:
      continue
    u1x, u1y = v1x / l1, v1y / l1
    u2x, u2y = v2x / l2, v2y / l2
    dot = u1x * u2x + u1y * u2y
    if abs(dot) <= 0.15:
      setback = min(eff_chamfer, 0.45 * l1, 0.45 * l2)
      if setback >= 0.02:
        chamfered.append((bx - u1x * setback, by - u1y * setback))
        chamfered.append((bx + u2x * setback, by + u2y * setback))
        continue
    chamfered.append((bx, by))
  chamfered.append(pts[-1])
  return _merge_collinear_2d(chamfered)


def route_octilinear_clean(
    *args: Any,
    start_horizontal: bool | None = None,
    chamfer_mm: float = 0.0,
    **kwargs: Any,
) -> list[Any]:
  """Routes a clean 0/45/90-deg octilinear trace without Manhattan staircases.

  Accepts either `route_octilinear_clean((x0, y0), (x1, y1), ...)` or
  `route_octilinear_clean(x0, y0, x1, y1, ...)`, plus optional `waypoints` /
  `via_points`. When `board` is passed (`kiutils` Board), appends `Segment`
  items directly to `board.traceItems`.

  Args:
    *args: Start/end `(x, y)` tuples, waypoint sequence, or `x0, y0, x1, y1`.
    start_horizontal: Optional initial segment orientation preference.
    chamfer_mm: Optional corner chamfer setback in mm.
    **kwargs: Optional `start`, `end`, `board`, `as_segments`, `width_mm`,
      `layer`, and `net` options.

  Returns:
    List of octilinear `(x, y)` coordinate tuples, or `kiutils` `Segment`
    objects when `as_segments=True` or `board` is provided.
  """
  if "start" in kwargs and "end" in kwargs:
    p_start = (float(kwargs["start"][0]), float(kwargs["start"][1]))
    p_end = (float(kwargs["end"][0]), float(kwargs["end"][1]))
    chain = [p_start, p_end]
  elif len(args) == 1 and isinstance(args[0], Sequence):
    chain = [(float(p[0]), float(p[1])) for p in args[0]]
  elif len(args) >= 4 and all(isinstance(v, (int, float)) for v in args[:4]):
    chain = [
        (float(args[0]), float(args[1])),
        (float(args[2]), float(args[3])),
    ]
  elif len(args) >= 2:
    chain = [(float(p[0]), float(p[1])) for p in args]
  else:
    raise ValueError(
        "route_octilinear_clean expects `(start_xy, end_xy)` or `(x0, y0, x1,"
        " y1)`."
    )

  routed: list[tuple[float, float]] = []
  for idx in range(len(chain) - 1):
    leg = _octilinear_waypoints_2pt(
        chain[idx], chain[idx + 1], start_horizontal=start_horizontal
    )
    if routed:
      routed.extend(leg[1:])
    else:
      routed.extend(leg)
  pts = simplify_collinear_and_chamfer_45(routed, chamfer_mm=chamfer_mm)

  board_obj = kwargs.get("board")
  as_segments = bool(kwargs.get("as_segments", False) or board_obj is not None)
  if as_segments:
    try:
      from kiutils.items.brditems import Segment  # pylint: disable=g-import-not-at-top  # type: ignore[import-not-found]
      from kiutils.items.common import Position  # pylint: disable=g-import-not-at-top  # type: ignore[import-not-found]

      width_val = float(kwargs.get("width_mm", kwargs.get("width", 0.25)))
      layer_val = str(kwargs.get("layer", "F.Cu"))
      net_val = int(kwargs.get("net", 0))
      segs = [
          Segment(
              start=Position(X=pts[i][0], Y=pts[i][1]),
              end=Position(X=pts[i + 1][0], Y=pts[i + 1][1]),
              width=width_val,
              layer=layer_val,
              net=net_val,
              tstamp=str(uuid.uuid4()),
          )
          for i in range(len(pts) - 1)
      ]
      if board_obj is not None and hasattr(board_obj, "traceItems"):
        board_obj.traceItems.extend(segs)
      return segs
    except ImportError:
      pass
  return pts


@functools.lru_cache(maxsize=1)
def _get_kicad_routing_helpers_src() -> str:
  """Builds KiCad runner routing helpers from top-level octilinear routing."""
  preamble = textwrap.dedent("""\
      from __future__ import annotations

      from collections.abc import Sequence
      import math
      from typing import Any
      import uuid

      def _point_to_seg_dist_2d(px, py, ax, ay, bx, by):
        dx, dy = bx - ax, by - ay
        l2 = dx * dx + dy * dy
        if l2 <= 1e-12:
          return math.hypot(px - ax, py - ay)
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / l2))
        return math.hypot(px - (ax + t * dx), py - (ay + t * dy))

      def _seg_to_seg_dist_2d(ax, ay, bx, by, cx, cy, dx, dy):
        def _orient(p1x, p1y, p2x, p2y, p3x, p3y):
          return (p2x - p1x) * (p3y - p1y) - (p2y - p1y) * (p3x - p1x)
        o1 = _orient(ax, ay, bx, by, cx, cy)
        o2 = _orient(ax, ay, bx, by, dx, dy)
        o3 = _orient(cx, cy, dx, dy, ax, ay)
        o4 = _orient(cx, cy, dx, dy, bx, by)
        if (o1 * o2 < 0.0) and (o3 * o4 < 0.0):
          return 0.0
        return min(
            _point_to_seg_dist_2d(ax, ay, cx, cy, dx, dy),
            _point_to_seg_dist_2d(bx, by, cx, cy, dx, dy),
            _point_to_seg_dist_2d(cx, cy, ax, ay, bx, by),
            _point_to_seg_dist_2d(dx, dy, ax, ay, bx, by),
        )

      def _max_chain_deviation_mm(orig_pts, simp_pts):
        if len(simp_pts) < 2:
          return float("inf")
        max_dev = 0.0
        for px, py in orig_pts:
          best = float("inf")
          for k in range(len(simp_pts) - 1):
            d = _point_to_seg_dist_2d(
                px, py,
                simp_pts[k][0], simp_pts[k][1],
                simp_pts[k + 1][0], simp_pts[k + 1][1],
            )
            if d < best:
              best = d
          if best > max_dev:
            max_dev = best
        return max_dev
      """)
  shared_src = "\n\n".join(
      textwrap.dedent(inspect.getsource(fn)).rstrip()
      for fn in (
          _octilinear_waypoints_2pt,
          _merge_collinear_2d,
          simplify_collinear_and_chamfer_45,
          route_octilinear_clean,
      )
  )
  postamble = textwrap.dedent("""\
      def _ensure_kiutils_tstamps(board_obj):
        for attr_name in ("traceItems", "zones", "graphicItems", "footprints"):
          coll = getattr(board_obj, attr_name, None)
          if not isinstance(coll, list):
            continue
          for item in coll:
            if hasattr(item, "tstamp") and not getattr(item, "tstamp", None):
              try:
                item.tstamp = str(uuid.uuid4())
              except Exception:
                pass

      def _collect_board_obstacles(board_obj, trace_items):
        vias = []
        segs = []
        pads = []
        for t_idx, it in enumerate(trace_items):
          tname = type(it).__name__
          if tname == "Via":
            try:
              vias.append((float(it.position.X), float(it.position.Y), 0.5 * float(it.size), it.net))
            except Exception:
              pass
          elif tname == "Segment":
            try:
              segs.append((
                  t_idx,
                  float(it.start.X), float(it.start.Y),
                  float(it.end.X), float(it.end.Y),
                  0.5 * float(it.width),
                  it.layer,
                  it.net,
              ))
            except Exception:
              pass
        for fp in (getattr(board_obj, "footprints", None) or []):
          try:
            fx = float(fp.position.X)
            fy = float(fp.position.Y)
            fang = math.radians(float(getattr(fp.position, "angle", 0.0) or 0.0))
            ca, sa = math.cos(fang), math.sin(fang)
          except Exception:
            fx, fy, ca, sa = 0.0, 0.0, 1.0, 0.0
          for pad in (getattr(fp, "pads", None) or []):
            try:
              lx, ly = float(pad.position.X), float(pad.position.Y)
              px = fx + lx * ca + ly * sa
              py = fy - lx * sa + ly * ca
              pr = 0.5 * max(float(pad.size.X), float(pad.size.Y))
              pnet = getattr(getattr(pad, "net", None), "number", None)
              players = set(getattr(pad, "layers", None) or ())
              pads.append((px, py, pr, pnet, players))
            except Exception:
              pass
        return vias, segs, pads

      def _chain_violates_obstacles(pts, c_net, c_layer, c_width, skip_range, vias, segs, pads, clearance_mm=0.22):
        half_w = 0.5 * c_width
        lo_i, hi_i = skip_range
        for k in range(len(pts) - 1):
          ax, ay = pts[k]
          bx, by = pts[k + 1]
          for vx, vy, vr, vnet in vias:
            if vnet == c_net:
              continue
            if _point_to_seg_dist_2d(vx, vy, ax, ay, bx, by) < (half_w + vr + clearance_mm):
              return True
          for px, py, pr, pnet, players in pads:
            if pnet == c_net:
              continue
            if players and (c_layer not in players) and ("*.Cu" not in players):
              continue
            if _point_to_seg_dist_2d(px, py, ax, ay, bx, by) < (half_w + pr + clearance_mm):
              return True
          for s_idx, sx0, sy0, sx1, sy1, sr, slayer, snet in segs:
            if lo_i <= s_idx < hi_i or snet == c_net or slayer != c_layer:
              continue
            if _seg_to_seg_dist_2d(ax, ay, bx, by, sx0, sy0, sx1, sy1) < (half_w + sr + clearance_mm):
              return True
        return False

      def _coalesce_kiutils_staircase_traces(board_obj):
        items = getattr(board_obj, "traceItems", None)
        if not isinstance(items, list) or len(items) < 2:
          return
        try:
          from kiutils.items.brditems import Segment
          from kiutils.items.common import Position
        except Exception:
          return
        vias, obs_segs, obs_pads = _collect_board_obstacles(board_obj, items)
        new_items = []
        idx = 0
        n_items = len(items)
        while idx < n_items:
          cur = items[idx]
          if type(cur).__name__ != "Segment":
            new_items.append(cur)
            idx += 1
            continue
          chain_pts = [(float(cur.start.X), float(cur.start.Y)), (float(cur.end.X), float(cur.end.Y))]
          c_net, c_layer, c_width = cur.net, cur.layer, float(cur.width)
          end_idx = idx + 1
          while end_idx < n_items:
            nxt = items[end_idx]
            if (
                type(nxt).__name__ == "Segment"
                and nxt.net == c_net
                and nxt.layer == c_layer
                and abs(float(nxt.width) - c_width) <= 1e-5
                and math.hypot(float(nxt.start.X) - chain_pts[-1][0], float(nxt.start.Y) - chain_pts[-1][1]) <= 1e-4
            ):
              chain_pts.append((float(nxt.end.X), float(nxt.end.Y)))
              end_idx += 1
            else:
              break
          if end_idx - idx >= 2:
            simp_pts = simplify_collinear_and_chamfer_45(chain_pts, chamfer_mm=0.0)
            if (
                len(simp_pts) >= 2
                and len(simp_pts) - 1 < (end_idx - idx)
                and _max_chain_deviation_mm(chain_pts, simp_pts) < 0.15
                and not _chain_violates_obstacles(
                    simp_pts, c_net, c_layer, c_width, (idx, end_idx), vias, obs_segs, obs_pads
                )
            ):
              for p_i in range(len(simp_pts) - 1):
                new_items.append(
                    Segment(
                        start=Position(X=simp_pts[p_i][0], Y=simp_pts[p_i][1]),
                        end=Position(X=simp_pts[p_i + 1][0], Y=simp_pts[p_i + 1][1]),
                        width=c_width,
                        layer=c_layer,
                        net=c_net,
                        tstamp=str(uuid.uuid4()),
                    )
                )
              idx = end_idx
              continue
          new_items.extend(items[idx:end_idx])
          idx = end_idx
        board_obj.traceItems = new_items
      """)
  return f"{preamble}\n{shared_src}\n\n{postamble}"


class SubprocessCancelledError(RuntimeError):
  """Raised when an active MCP cancellation aborts a running subprocess."""


class SubprocessStalledError(RuntimeError):
  """Raised when a headless CAD/CAE binary hits a provable zero-activity stall."""

  def __init__(
      self,
      message: str,
      *,
      error_code: str = "opensource_idle_stall_timeout",
      reason: str = "idle_stall_timeout",
      liveness: Mapping[str, Any] | None = None,
      stdout: str = "",
      stderr: str = "",
  ) -> None:
    super().__init__(message)
    self.error_code = error_code
    self.reason = reason
    self.liveness = dict(liveness or {})
    self.stdout = stdout
    self.stderr = stderr


DEFAULT_OPENSOURCE_COMPILED_IDLE_STALL_S = 60.0
_OS_SUBPROCESS_OUTPUT_MAX_CHARS = 1_048_576
_COMPILED_STALL_WATCHDOG_BINARIES = frozenset({
    "gmsh",
    "ccx",
    "calculix",
    "ngspice",
    "openscad",
    "blender",
    "kicad-cli",
    "freecadcmd",
    "freecad",
})

_ACTIVE_CANCEL_LOCAL = threading.local()
_ACTIVE_LIVENESS_LOCAL = threading.local()


def set_active_cancel_event(
    event: threading.Event | None,
) -> threading.Event | None:
  """Binds the current thread's cancellation event and returns the prior one."""
  prev = getattr(_ACTIVE_CANCEL_LOCAL, "event", None)
  _ACTIVE_CANCEL_LOCAL.event = event
  return prev


def get_active_cancel_event() -> threading.Event | None:
  """Returns the active cancellation event bound to the current thread."""
  ev = getattr(_ACTIVE_CANCEL_LOCAL, "event", None)
  return ev if isinstance(ev, threading.Event) else None


def set_active_liveness_sink(
    sink: dict[str, Any] | None,
) -> dict[str, Any] | None:
  """Binds a mutable dict receiving live process-tree liveness snapshots."""
  prev = getattr(_ACTIVE_LIVENESS_LOCAL, "sink", None)
  _ACTIVE_LIVENESS_LOCAL.sink = sink
  return prev


def get_active_liveness_sink() -> dict[str, Any] | None:
  """Returns the active liveness sink bound to the current thread."""
  sink = getattr(_ACTIVE_LIVENESS_LOCAL, "sink", None)
  return sink if isinstance(sink, dict) else None


def _drain_text_stream_bounded(
    stream: Any,
    chunks: list[str],
    byte_counter: list[int],
    lock: threading.Lock,
) -> None:
  """Drains a subprocess text pipe into bounded tail chunks without deadlocking."""
  if stream is None:
    return
  total_chars = 0
  try:
    while True:
      chunk = stream.read(4096)
      if not chunk:
        break
      with lock:
        byte_counter[0] += len(chunk)
        chunks.append(chunk)
        total_chars += len(chunk)
        while total_chars > _OS_SUBPROCESS_OUTPUT_MAX_CHARS and len(chunks) > 1:
          dropped = chunks.pop(0)
          total_chars -= len(dropped)
  except (OSError, ValueError):
    pass


def _tail_text_chunks(chunks: Sequence[str], max_chars: int = 8192) -> str:
  """Returns up to `max_chars` trailing characters across chunk boundaries."""
  if not chunks or max_chars <= 0:
    return ""
  acc = 0
  keep_from = len(chunks)
  for idx in range(len(chunks) - 1, -1, -1):
    acc += len(chunks[idx])
    keep_from = idx
    if acc >= max_chars:
      break
  return "".join(chunks[keep_from:])[-max_chars:]


def _is_compiled_stall_watchdog_cmd(cmd: Sequence[str]) -> bool:
  """Returns True if `cmd[0]` is a compiled headless CAD/CAE solver binary."""
  if not cmd:
    return False
  exe_name = os.path.basename(str(cmd[0] or "")).strip().lower()
  if exe_name.endswith(".exe"):
    exe_name = exe_name[:-4]
  return exe_name in _COMPILED_STALL_WATCHDOG_BINARIES


def _reap_proc_group(
    proc: subprocess.Popen[Any], use_new_session: bool
) -> None:
  """Kills a subprocess (and its process tree/group) on abort or timeout."""
  if os.name == "nt":
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 0:
      try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=1.0,
            creationflags=_windows_no_window_creationflags(),
            check=False,
        )
      except (OSError, subprocess.SubprocessError):
        # Best-effort kill: WMI-restricted hosts may timeout or lack taskkill.
        pass
    try:
      if proc.poll() is None:
        proc.kill()
    except OSError:
      # Child may have exited concurrently between poll() and kill().
      pass
    return
  if use_new_session and hasattr(os, "killpg"):
    try:
      os.killpg(proc.pid, signal.SIGKILL)
      return
    except OSError:
      pass
  try:
    proc.kill()
  except OSError:
    pass


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  """Standalone fallback when `host_sdk.py.types` is not imported."""

  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = dataclasses.field(
      default_factory=lambda: _resolve_function_call_timeout_seconds(3600)
  )


def _is_external_mode() -> bool:
  """Returns True when running inside an external (non-corporate) bundle."""
  if corp_overlay is not None:
    return bool(corp_overlay.is_external_mode())
  return os.environ.get("GEMCAD_EXTERNAL_MODE", "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )


def _resolve_install_script_path_str() -> str:
  """Resolves `gemcad/install_opensource_cad_linux.sh` using `os.path`."""
  here = os.path.dirname(os.path.realpath(__file__))
  candidates: list[str] = [
      os.path.join(
          os.path.dirname(here), "gemcad", "install_opensource_cad_linux.sh"
      ),
      os.path.join(here, "install_opensource_cad_linux.sh"),
  ]
  if not _is_external_mode():
    candidates.append(
        os.path.join(
            _safe_user_home_dir(),
            ".gemini",
            "config",
            "plugins",
            "gemcad",
            "bin",
            "install_opensource_cad_linux.sh",
        )
    )
  for candidate in candidates:
    if os.path.isfile(candidate):
      return candidate
  return candidates[0]


def resolve_install_script_path() -> pathlib.Path:
  """Resolves `gemcad/install_opensource_cad_linux.sh` relative to this file.

  Returns:
    Path to `install_opensource_cad_linux.sh` in the repository or plugin
    bundle.
  """
  return pathlib.Path(_resolve_install_script_path_str())


def _safe_install_script_path_str() -> str:
  """Returns the install script path string safely across OSes."""
  try:
    return str(resolve_install_script_path())
  except NotImplementedError:
    return _resolve_install_script_path_str()


def _resolve_reported_install_script() -> str:
  """Returns the installer script path for payloads, or empty in external/NT."""
  if _is_external_mode() or os.name == "nt":
    return ""
  return _safe_install_script_path_str()


_TRUTHY_PIP_VALUES = frozenset({"1", "true", "yes", "on"})
_EXACT_PIP_PIN_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,-]+\])?"
    r"==[A-Za-z0-9._+!-]+(?:\s*;\s*[^#\\]+)?$"
)
_SHA256_HASH_FLAG_RE = re.compile(r"^--hash=sha256:[0-9a-fA-F]{64}$")
_PEP263_CODING_RE = re.compile(r"coding[:=]\s*[-\w.]+", re.IGNORECASE)
_PIP_COMMENT_RE = re.compile(r"(^|\s+)#.*$")
_DISALLOWED_LINE_CHARS: tuple[str, ...] = (
    "\x0b",
    "\x0c",
    "\x1c",
    "\x1d",
    "\x1e",
    "\x85",
    "\u2028",
    "\u2029",
)
_DISALLOWED_BOMS: tuple[bytes, ...] = (
    b"\xef\xbb\xbf",
    b"\xff\xfe\x00\x00",
    b"\x00\x00\xfe\xff",
    b"\xff\xfe",
    b"\xfe\xff",
)
_LOCKFILE_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "--upgrade",
    "-u",
    "--editable",
    "-e",
    "--find-links",
    "-f",
    "--index-url",
    "-i",
    "--extra-index-url",
    "--trusted-host",
    "--no-deps",
    "--requirement",
    "-r",
    "--constraint",
    "-c",
)
_LOCKFILE_FORBIDDEN_SCHEMES: tuple[str, ...] = (
    "git+",
    "hg+",
    "svn+",
    "bzr+",
    "http://",
    "https://",
    "file://",
)


def _resolve_cad_venv_requirements_lockfile_str(
    *,
    core_only: bool = True,
    explicit_lockfile: str = "",
    base_dir: str = "",
) -> str:
  """Resolves an explicit, env-configured, or bundled lockfile path string."""
  if explicit_lockfile.strip():
    return os.path.expanduser(explicit_lockfile.strip())
  env_path = os.environ.get("GEMCAD_CAD_VENV_REQUIREMENTS_FILE", "").strip()
  if env_path:
    return os.path.expanduser(env_path)
  search_dirs: list[str] = []
  if base_dir:
    search_dirs.append(base_dir)
  else:
    here = os.path.dirname(os.path.realpath(__file__))
    parent = os.path.dirname(here)
    search_dirs.extend([os.path.join(parent, "gemcad"), here, parent])
  names = (
      ("cad_venv_requirements_core.txt", "cad_venv_requirements.txt")
      if core_only
      else ("cad_venv_requirements.txt",)
  )
  for root in search_dirs:
    for fname in names:
      cand = os.path.join(root, "data", fname)
      if os.path.isfile(cand):
        return cand
  return ""


def resolve_cad_venv_requirements_lockfile(
    *,
    core_only: bool = True,
    explicit_lockfile: str = "",
    base_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
  """Resolves an explicit, env-configured, or bundled pip hash lockfile.

  Args:
    core_only: When True, prefers `cad_venv_requirements_core.txt` over
      `cad_venv_requirements.txt` when probing bundled `data/` paths.
    explicit_lockfile: Optional explicit lockfile path override.
    base_dir: Optional directory containing bundled `data/` lockfiles.

  Returns:
    Resolved `pathlib.Path` when an explicit/env path is configured (even if
    missing, so callers fail closed) or when a bundled lockfile exists on disk;
    otherwise `None`.
  """
  resolved = _resolve_cad_venv_requirements_lockfile_str(
      core_only=core_only,
      explicit_lockfile=explicit_lockfile,
      base_dir=str(base_dir) if base_dir is not None else "",
  )
  return pathlib.Path(resolved) if resolved else None


def validate_hash_pinned_requirements_file(
    lockfile_path: pathlib.Path | str,
) -> tuple[bool, str]:
  """Validates that a requirements lockfile is fail-closed for `--require-hashes`.

  Args:
    lockfile_path: Path to a pip requirements lockfile.

  Returns:
    Tuple `(is_valid, error_reason)`. `error_reason` is empty when valid.
  """
  path_str = os.fspath(lockfile_path)
  if not os.path.isfile(path_str):
    return False, f"lockfile_not_found:{path_str}"
  try:
    with open(path_str, "rb") as fh:
      raw_bytes = fh.read()
  except OSError as exc:
    return False, f"lockfile_unreadable:{exc}"

  for bom in _DISALLOWED_BOMS:
    if raw_bytes.startswith(bom):
      return False, "lockfile_bom_not_allowed"
  if b"\x00" in raw_bytes:
    return False, "lockfile_nul_byte"
  try:
    raw_text = raw_bytes.decode("utf-8")
  except UnicodeDecodeError as exc:
    return False, f"lockfile_invalid_utf8:{exc}"

  if any(ch in raw_text for ch in _DISALLOWED_LINE_CHARS):
    return False, "lockfile_disallowed_line_separator"
  raw_lines = [
      line[:-1] if line.endswith("\r") else line
      for line in raw_text.split("\n")
  ]
  if any("\r" in line for line in raw_lines):
    return False, "lockfile_disallowed_cr"
  expected_split = raw_lines[:-1] if raw_text.endswith("\n") else raw_lines
  if raw_text.splitlines() != expected_split:
    return False, "lockfile_splitlines_mismatch"

  for header_line in raw_lines[:2]:
    if _PEP263_CODING_RE.search(header_line):
      return False, "lockfile_encoding_declaration_not_allowed"

  logical_lines: list[str] = []
  buf = ""
  for raw_line in raw_lines:
    if raw_line.rstrip(" \t").endswith("\\"):
      if not raw_line.endswith("\\"):
        return False, "lockfile_trailing_whitespace_after_backslash"
      if "#" in raw_line:
        return False, "lockfile_ambiguous_comment_continuation"
      buf += raw_line[:-1]
      continue
    logical_lines.append(buf + raw_line if buf else raw_line)
    buf = ""
  if buf:
    return False, "lockfile_dangling_line_continuation"

  entry_count = 0
  for entry in logical_lines:
    clean_entry = _PIP_COMMENT_RE.sub("", entry).strip()
    if not clean_entry:
      continue
    if "${" in clean_entry:
      return False, f"lockfile_env_var_expansion:{clean_entry}"
    lower_entry = clean_entry.lower()
    for scheme in _LOCKFILE_FORBIDDEN_SCHEMES:
      if scheme in lower_entry:
        return False, f"lockfile_forbidden_url:{clean_entry}"
    try:
      tokens = shlex.split(clean_entry)
    except ValueError as exc:
      return False, f"lockfile_malformed_quoting:{exc}"
    if not tokens:
      continue
    for tok in tokens:
      tok_low = tok.lower()
      if tok_low in _LOCKFILE_FORBIDDEN_TOKENS or any(
          tok_low.startswith(f"{flag}=") for flag in _LOCKFILE_FORBIDDEN_TOKENS
      ):
        return False, f"lockfile_forbidden_option:{tok}"
    hash_tokens = [tok for tok in tokens if tok.startswith("--hash=")]
    non_hash_tokens = [tok for tok in tokens if not tok.startswith("--hash=")]
    if not non_hash_tokens:
      return False, f"lockfile_missing_requirement:{clean_entry}"
    if any(tok.startswith("-") for tok in non_hash_tokens):
      return False, f"lockfile_unsupported_option:{clean_entry}"
    req_spec = " ".join(non_hash_tokens)
    if not _EXACT_PIP_PIN_RE.fullmatch(req_spec):
      return False, f"lockfile_unpinned_requirement:{req_spec}"
    if not hash_tokens:
      return False, f"lockfile_missing_sha256_hash:{req_spec}"
    for htok in hash_tokens:
      if not _SHA256_HASH_FLAG_RE.fullmatch(htok):
        return False, f"lockfile_invalid_hash:{htok}"
    entry_count += 1

  if entry_count == 0:
    return False, f"lockfile_empty:{lockfile_path}"
  return True, ""


_PS_UNSAFE_PATH_CHARS = frozenset(
    {"\r", "\n", "\x00", "\u2018", "\u2019", "\u201a", "\u201b"}
)


def build_install_remediation_command(backend: str = "local") -> str:
  """Builds the 1-line installer command for Linux/macOS/Windows hosts.

  Honors `GEMCAD_CAD_VENV_REQUIREMENTS_FILE` and `GEMCAD_REQUIRE_PIP_HASHES`
  fail-closed: when hash verification is requested or a lockfile is configured,
  validates the lockfile via `validate_hash_pinned_requirements_file()` and
  returns `""` instead of an unhashed or unvalidated `pip install` command if
  validation fails.

  Args:
    backend: Active backend identifier (`'local'` or `'xbox'`).

  Returns:
    Shell command string to install the open-source CAD/ECAD/CAE stack, or `""`
    when hash verification is required and cannot be satisfied.
  """
  env_require_hashes = (
      os.environ.get("GEMCAD_REQUIRE_PIP_HASHES", "").strip().lower()
      in _TRUTHY_PIP_VALUES
  )
  lockfile_str = _resolve_cad_venv_requirements_lockfile_str(core_only=True)
  if lockfile_str:
    lock_ok, _ = validate_hash_pinned_requirements_file(lockfile_str)
    if not lock_ok:
      return ""
    if any(ch in lockfile_str for ch in ("\r", "\n", "\x00")):
      return ""
    if os.name == "nt":
      if any(ch in lockfile_str for ch in _PS_UNSAFE_PATH_CHARS):
        return ""
      explicit_data = _resolve_explicit_gemcad_data_dir()
      local_app_env = os.environ.get("LOCALAPPDATA", "").strip()
      if explicit_data or not local_app_env:
        venv_dir = os.path.join(_resolve_gemcad_data_root(), "venv")
        if any(ch in venv_dir for ch in _PS_UNSAFE_PATH_CHARS):
          return ""
        venv_arg = _ps_single_quote(venv_dir)
        py_arg = _ps_single_quote(
            os.path.join(venv_dir, "Scripts", "python.exe")
        )
      else:
        venv_arg = '"$env:LOCALAPPDATA\\gemcad\\venv"'
        py_arg = '"$env:LOCALAPPDATA\\gemcad\\venv\\Scripts\\python.exe"'
      return (
          f"py -3 -m venv {venv_arg}; "
          f"if ($?) {{ & {py_arg} "
          "-m pip install --require-hashes -r "
          f"{_ps_single_quote(lockfile_str)} }}"
      )
    return (
        "python3 -m venv ~/.cache/gemcad/venv "
        "&& ~/.cache/gemcad/venv/bin/pip install --require-hashes -r "
        f"{shlex.quote(lockfile_str)}"
    )
  if env_require_hashes:
    return ""

  pinned_core = " ".join(
      f"{pkg}=={GDM_PINNED_PYTHON_STACK[pkg]}"
      for pkg in _REMEDIATION_CORE_PACKAGES
  )
  if os.name == "nt":
    explicit_data = _resolve_explicit_gemcad_data_dir()
    local_app_env = os.environ.get("LOCALAPPDATA", "").strip()
    if explicit_data or not local_app_env:
      venv_dir = os.path.join(_resolve_gemcad_data_root(), "venv")
      if any(ch in venv_dir for ch in _PS_UNSAFE_PATH_CHARS):
        return ""
      venv_arg = _ps_single_quote(venv_dir)
      py_arg = _ps_single_quote(os.path.join(venv_dir, "Scripts", "python.exe"))
    else:
      venv_arg = '"$env:LOCALAPPDATA\\gemcad\\venv"'
      py_arg = '"$env:LOCALAPPDATA\\gemcad\\venv\\Scripts\\python.exe"'
    return (
        f"py -3 -m venv {venv_arg}; "
        f"if ($?) {{ & {py_arg} "
        f"-m pip install {_PINNED_PIP_SPEC} {pinned_core} }}"
    )
  script_path = resolve_install_script_path()
  if _is_external_mode() or not script_path.is_file():
    return (
        "python3 -m venv ~/.cache/gemcad/venv "
        f"&& ~/.cache/gemcad/venv/bin/pip install {_PINNED_PIP_SPEC} "
        f"{pinned_core}"
    )
  if backend == "xbox":
    return f"bash {shlex.quote(str(script_path))} --venv-dir=/opt/cad-venv"
  return f"bash {shlex.quote(str(script_path))}"


def _path_is_inside_plugin_root(path_str: str) -> bool:
  """Returns True if `path_str` resolves inside `PLUGIN_ROOT` or `GEMCAD_PLUGIN_ROOT`."""
  if not path_str:
    return False
  try:
    cand_rp = os.path.normcase(os.path.realpath(os.path.expanduser(path_str)))
  except OSError:
    return False
  for env_key in ("PLUGIN_ROOT", "GEMCAD_PLUGIN_ROOT"):
    root_val = os.environ.get(env_key, "").strip()
    if not root_val:
      continue
    try:
      root_rp = os.path.normcase(os.path.realpath(os.path.expanduser(root_val)))
      if os.path.commonpath([cand_rp, root_rp]) == root_rp:
        return True
    except (OSError, ValueError):
      continue
  return False


def _discover_venv_python_candidates() -> list[str]:
  """Returns candidate Python interpreters ordered by ABI-isolated CAD venv priority.

  Follows ABI isolation and plugin-hygiene rules: resolves
  `GEMCAD_OPENSOURCE_PYTHON`, `GEMCAD_CAD_VENV_PYTHON`, `GEMCAD_OS_VENV`,
  `GEMCAD_CAD_VENV`, `${GEMCAD_DATA_DIR}/venv`, `~/.cache/gemcad/venv`, legacy
  `~/.gemini/gemcad_cad_venv`, or `/opt/cad-venv` first (strictly outside
  `${PLUGIN_ROOT}`), falling back to `sys.executable` and `PATH` while skipping
  Windows Store `WindowsApps` stub aliases. Deduplicates symlink aliases
  (`python` vs `python3`) via `os.path.realpath()` so each unique interpreter
  is probed at most once.
  """
  candidates: list[str] = []
  seen_keys: set[tuple[str, str]] = set()

  def _add_candidate(path_str: str) -> None:
    if not path_str or _is_windows_apps_stub(path_str):
      return
    abs_p = os.path.abspath(os.path.expanduser(path_str))
    if _is_windows_apps_stub(abs_p) or not os.path.isfile(abs_p):
      return
    if os.name != "nt" and not os.access(abs_p, os.X_OK):
      return
    if _path_is_inside_plugin_root(abs_p):
      return
    try:
      dir_rp = os.path.realpath(os.path.dirname(abs_p))
      bin_rp = os.path.realpath(abs_p)
      if _is_windows_apps_stub(bin_rp):
        return
      key = (os.path.normcase(dir_rp), os.path.normcase(bin_rp))
    except OSError:
      key = (
          os.path.normcase(os.path.dirname(abs_p)),
          os.path.normcase(abs_p),
      )
    if key in seen_keys or abs_p in candidates:
      return
    seen_keys.add(key)
    candidates.append(abs_p)

  for py_env_key in ("GEMCAD_OPENSOURCE_PYTHON", "GEMCAD_CAD_VENV_PYTHON"):
    explicit_py = os.environ.get(py_env_key, "").strip()
    if explicit_py:
      _add_candidate(explicit_py)

  venv_roots: list[str] = []
  for venv_env_key in ("GEMCAD_OS_VENV", "GEMCAD_CAD_VENV"):
    env_venv = os.environ.get(venv_env_key, "").strip()
    if env_venv:
      venv_roots.append(os.path.expanduser(env_venv))
  for data_env_key in (
      "GEMCAD_DATA_DIR",
      "ANTIGRAVITY_PLUGIN_DATA",
      "PLUGIN_DATA",
  ):
    data_dir = os.environ.get(data_env_key, "").strip()
    if data_dir:
      venv_roots.append(os.path.join(os.path.expanduser(data_dir), "venv"))
  if os.name == "nt":
    local_app_venv, _, _, _ = _windows_root_dirs()
    if local_app_venv:
      venv_roots.append(os.path.join(local_app_venv, "gemcad", "venv"))
  home_dir = _safe_user_home_dir()
  venv_roots.extend([
      os.path.join(home_dir, ".cache", "gemcad", "venv"),
      os.path.join(home_dir, ".gemini", "gemcad_cad_venv"),
  ])
  if os.name != "nt":
    venv_roots.append("/opt/cad-venv")
  venv_roots.append(
      os.path.join(home_dir, ".local", "share", "gemcad_opensource_venv")
  )
  if os.name != "nt":
    venv_roots.append("/opt/gemcad_opensource_venv")
  else:
    venv_roots.extend([
        r"C:\cad_pool\venv",
        r"C:\cad_pool\gemcad_venv",
    ])
  rel_py_order = (
      (("Scripts", "python.exe"), ("bin", "python"), ("bin", "python3"))
      if os.name == "nt"
      else (("bin", "python"), ("bin", "python3"), ("Scripts", "python.exe"))
  )
  for root in venv_roots:
    for sub_dir, exe_name in rel_py_order:
      cand = os.path.join(root, sub_dir, exe_name)
      if os.path.isfile(cand):
        _add_candidate(cand)

  if os.name == "nt":
    local_app, _, prog_files, _ = _windows_root_dirs()
    win_py_cands: list[str] = []
    for ver in ("315", "314", "313", "312", "311", "310"):
      if local_app:
        win_py_cands.append(
            os.path.join(
                local_app, "Programs", "Python", f"Python{ver}", "python.exe"
            )
        )
      win_py_cands.append(
          os.path.join(prog_files, f"Python{ver}", "python.exe")
      )
      win_py_cands.append(rf"C:\Python{ver}\python.exe")
    for wcand in win_py_cands:
      _add_candidate(wcand)

  if sys.executable:
    _add_candidate(sys.executable)
  which_names = ("python", "python3") if os.name == "nt" else ("python3",)
  for py_name in which_names:
    sys_py = _which_non_windows_apps(py_name)
    if sys_py:
      _add_candidate(sys_py)
  return candidates


def _bounded_depth_globs(
    base_pattern: str, leaf_pattern: str, max_depth: int = 2
) -> list[str]:
  """Expands bounded depth `0..max_depth` glob patterns without `**` walks."""
  return [
      os.path.join(base_pattern, *("*" for _ in range(depth)), leaf_pattern)
      for depth in range(max_depth + 1)
  ]


def _expand_windows_tool_globs(
    *,
    local_prog_parts: Sequence[tuple[str, ...]] = (),
    pf_parts: Sequence[tuple[str, ...]] = (),
    pf86_parts: Sequence[tuple[str, ...]] = (),
    fixed_globs: Sequence[str] = (),
) -> tuple[str, ...]:
  """Builds deduplicated Windows executable globs across install roots."""
  if os.name != "nt":
    return ()
  local_app, _, prog_files, prog_files_x86 = _windows_root_dirs()
  win_globs: list[str] = []
  local_prog = os.path.join(local_app, "Programs") if local_app else ""
  for base_dir, rel_specs in (
      (local_prog, local_prog_parts),
      (prog_files, pf_parts),
      (prog_files_x86, pf86_parts),
  ):
    if not base_dir:
      continue
    esc_base = glob.escape(base_dir)
    for parts in rel_specs:
      win_globs.append(os.path.join(esc_base, *parts))
  win_globs.extend(fixed_globs)
  return tuple(dict.fromkeys(win_globs))


def _discover_isolated_freecad_binary() -> str:
  """Locates FreeCAD as an isolated subprocess binary (`/opt/FreeCAD/AppRun` or `freecadcmd`)."""
  explicit = os.environ.get("GEMCAD_FREECAD_CMD", "").strip()
  if explicit:
    expanded = os.path.expanduser(explicit)
    if os.path.isfile(expanded):
      return expanded
  if os.name != "nt":
    for cand in (
        os.path.join(_safe_user_home_dir(), ".local", "bin", "freecadcmd"),
        "/opt/FreeCAD/AppRun",
        "/opt/freecad/AppRun",
    ):
      if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
  freecad_rels = (
      ("FreeCAD*", "bin", "freecadcmd.exe"),
      ("FreeCAD*", "bin", "FreeCADCmd.exe"),
  )
  return _which_cross_platform(
      ("freecadcmd", "FreeCADCmd", "freecad", "FreeCAD"),
      env_override_key="GEMCAD_FREECAD_CMD",
      windows_globs=_expand_windows_tool_globs(
          local_prog_parts=freecad_rels,
          pf_parts=freecad_rels,
          fixed_globs=(
              r"C:\Program Files\FreeCAD*\bin\freecadcmd.exe",
              r"C:\Program Files\FreeCAD*\bin\FreeCADCmd.exe",
          ),
      ),
  )


def _discover_openscad_binary() -> str:
  """Locates OpenSCAD CLI, preferring `openscad.com` on Windows."""
  scad_rels = (("OpenSCAD*", "openscad.com"), ("OpenSCAD*", "openscad.exe"))
  return _which_cross_platform(
      ("openscad.com", "openscad") if os.name == "nt" else ("openscad",),
      env_override_key="GEMCAD_OPENSCAD_BIN",
      windows_globs=_expand_windows_tool_globs(
          local_prog_parts=scad_rels,
          pf_parts=scad_rels,
          pf86_parts=scad_rels,
          fixed_globs=(
              r"C:\Program Files\OpenSCAD*\openscad.com",
              r"C:\Program Files\OpenSCAD*\openscad.exe",
              r"C:\Program Files (x86)\OpenSCAD*\openscad.com",
              r"C:\Program Files (x86)\OpenSCAD*\openscad.exe",
          ),
      ),
  )


def _discover_gmsh_binary() -> str:
  """Locates Gmsh CLI across Linux, macOS, and Windows install layouts."""
  gmsh_rels = (("gmsh*", "gmsh.exe"),)
  return _which_cross_platform(
      ("gmsh",),
      env_override_key="GEMCAD_GMSH_BIN",
      windows_globs=_expand_windows_tool_globs(
          local_prog_parts=gmsh_rels,
          pf_parts=gmsh_rels,
          fixed_globs=(r"C:\Program Files\gmsh*\gmsh.exe",),
      ),
  )


def _discover_ccx_binary() -> str:
  """Locates CalculiX (`ccx`) across Linux, macOS, and Windows."""
  win_globs: list[str] = []
  if os.name == "nt":
    local_app, user_profile, prog_files, _ = _windows_root_dirs()
    ccx_bases: list[tuple[str, int]] = []
    if local_app:
      ccx_bases.append(
          (os.path.join(glob.escape(local_app), "Programs", "CalculiX*"), 2)
      )
    if user_profile:
      scoop_dir = os.path.join(
          glob.escape(user_profile), "scoop", "apps", "calculix", "current"
      )
      ccx_bases.append((scoop_dir, 1))
    ccx_bases.append((os.path.join(glob.escape(prog_files), "CalculiX*"), 2))
    for leaf_pat, fixed_extra in (
        (
            "ccx.exe",
            (
                r"C:\Program Files\CalculiX*\bin\ccx.exe",
                r"C:\CalculiX*\ccx.exe",
                r"C:\CalculiX*\bin\ccx.exe",
            ),
        ),
        (
            "ccx_*.exe",
            (
                r"C:\Program Files\CalculiX*\bin\ccx_*.exe",
                r"C:\CalculiX*\ccx_*.exe",
                r"C:\CalculiX*\bin\ccx_*.exe",
            ),
        ),
    ):
      for base_dir, depth in ccx_bases:
        win_globs.extend(_bounded_depth_globs(base_dir, leaf_pat, depth))
      win_globs.extend(fixed_extra)
  return _which_cross_platform(
      ("ccx", "calculix-ccx", "ccx_MT"),
      env_override_key="GEMCAD_CCX_BIN",
      windows_globs=tuple(dict.fromkeys(win_globs)),
      exclude_name_substrings=("uninst", "setup", "launcher"),
  )


def _discover_kicad_cli_binary() -> str:
  """Locates `kicad-cli` across Linux, macOS, and Windows install layouts."""
  explicit_primary = os.environ.get("GEMCAD_KICAD_CLI", "").strip()
  env_key = "GEMCAD_KICAD_CLI_BIN"
  if explicit_primary and os.path.isfile(os.path.expanduser(explicit_primary)):
    env_key = "GEMCAD_KICAD_CLI"
  kicad_rels = (
      ("KiCad", "*", "bin", "kicad-cli.exe"),
      ("KiCad*", "bin", "kicad-cli.exe"),
  )
  return _which_cross_platform(
      ("kicad-cli",),
      env_override_key=env_key,
      windows_globs=_expand_windows_tool_globs(
          local_prog_parts=kicad_rels,
          pf_parts=kicad_rels,
          fixed_globs=(r"C:\Program Files\KiCad\*\bin\kicad-cli.exe",),
      ),
  )


def _discover_ngspice_binary() -> str:
  """Locates Ngspice CLI, preferring `ngspice_con` on Windows."""
  spice_rels = (("Spice64*", "bin", "ngspice_con.exe"),)
  return _which_cross_platform(
      ("ngspice_con", "ngspice")
      if os.name == "nt"
      else ("ngspice", "ngspice_con"),
      env_override_key="GEMCAD_NGSPICE_BIN",
      windows_globs=_expand_windows_tool_globs(
          local_prog_parts=spice_rels,
          pf_parts=spice_rels,
          fixed_globs=(
              r"C:\Program Files\Spice64\bin\ngspice_con.exe",
              r"C:\Spice64\bin\ngspice_con.exe",
              r"C:\Spice64*\bin\ngspice_con.exe",
          ),
      ),
  )


def _blender_version_sort_key(path_str: str) -> tuple[tuple[int, ...], str]:
  """Sort key ordering newer portable Blender version directories first."""
  dir_name = os.path.basename(os.path.dirname(path_str))
  nums = tuple(int(tok) for tok in re.findall(r"\d+", dir_name))
  return (nums, path_str)


def _discover_blender_binary() -> str:
  """Locates Blender (`blender` / `blender.exe`), preferring portable OIDN builds."""
  for env_key in ("GEMCAD_BLENDER_BIN", "BLENDER_PATH"):
    explicit = os.environ.get(env_key, "").strip()
    if explicit:
      expanded = os.path.expanduser(explicit)
      if os.path.isfile(expanded):
        return expanded
  win_globs: list[str] = []
  if os.name != "nt":
    home = _safe_user_home_dir()
    posix_candidates: list[str] = []
    if sys.platform == "darwin":
      posix_candidates.extend([
          "/Applications/Blender.app/Contents/MacOS/Blender",
          os.path.join(
              home,
              "Applications",
              "Blender.app",
              "Contents",
              "MacOS",
              "Blender",
          ),
      ])
    # Prefer portable official Blender builds (bundled with OpenImageDenoise)
    # before system /usr/bin/blender (apt builds often lack OIDN).
    for pattern in (
        os.path.join(home, ".gemini", "gemcad_tools", "blender*", "blender"),
        os.path.join(home, ".local", "opt", "blender*", "blender"),
        os.path.join(home, ".local", "blender-*", "blender"),
    ):
      for hit in sorted(
          glob.glob(pattern), key=_blender_version_sort_key, reverse=True
      ):
        posix_candidates.append(hit)
    posix_candidates.extend([
        os.path.join(home, ".gemini", "gemcad_tools", "blender", "blender"),
        os.path.join(home, ".local", "opt", "blender", "blender"),
        os.path.join(home, ".local", "blender-5.0.1", "blender"),
        os.path.join(home, ".local", "bin", "blender"),
        "/opt/blender/blender",
    ])
    for hit in sorted(
        glob.glob("/opt/blender*/blender"),
        key=_blender_version_sort_key,
        reverse=True,
    ):
      posix_candidates.append(hit)
    for cand in posix_candidates:
      if os.path.isfile(cand) and os.access(cand, os.X_OK):
        return cand
  else:
    local_app, _, prog_files, _ = _windows_root_dirs()
    if local_app:
      esc_local = glob.escape(local_app)
      win_globs.append(
          os.path.join(
              esc_local,
              "Programs",
              "Blender Foundation",
              "Blender*",
              "blender.exe",
          )
      )
    esc_pf = glob.escape(prog_files)
    win_globs.extend([
        os.path.join(esc_pf, "Blender Foundation", "Blender*", "blender.exe"),
        r"C:\Program Files\Blender Foundation\Blender*\blender.exe",
        r"C:\Tools\Blender*\blender.exe",
        r"C:\Tools\Blender*\*\blender.exe",
    ])
  return _which_cross_platform(
      ("blender",),
      env_override_key="GEMCAD_BLENDER_BIN",
      windows_globs=tuple(dict.fromkeys(win_globs)),
  )


def _which_cross_platform(
    binary_names: Sequence[str],
    env_override_key: str = "",
    windows_globs: Sequence[str] = (),
    exclude_name_substrings: Sequence[str] = (),
) -> str:
  """Locates a native CLI executable across Linux, XBox rootfs, and Windows."""
  if env_override_key:
    override = os.environ.get(env_override_key, "").strip()
    if override:
      expanded = os.path.expanduser(override)
      if os.path.isfile(expanded):
        return expanded

  extra_bin_dirs: list[str] = [
      os.path.dirname(venv_py) for venv_py in _discover_venv_python_candidates()
  ]
  if os.name != "nt":
    extra_bin_dirs.extend([
        os.path.join(_safe_user_home_dir(), ".local", "bin"),
        "/usr/local/bin",
    ])

  for bin_dir in extra_bin_dirs:
    for bname in binary_names:
      if os.name == "nt":
        exe_name = (
            bname
            if bname.lower().endswith((".exe", ".com", ".bat", ".cmd"))
            else f"{bname}.exe"
        )
      else:
        exe_name = bname
      cand = os.path.join(bin_dir, exe_name)
      if os.path.isfile(cand) and (os.name == "nt" or os.access(cand, os.X_OK)):
        return cand

  for bname in binary_names:
    found = _which_non_windows_apps(bname)
    if found:
      return found

  if os.name == "nt":
    lowered_excludes = tuple(s.lower() for s in exclude_name_substrings if s)
    for pattern in windows_globs:
      for hit in sorted(
          glob.glob(pattern), key=_natural_version_sort_key, reverse=True
      ):
        if not os.path.isfile(hit):
          continue
        if lowered_excludes:
          base_lower = os.path.basename(hit).lower()
          if any(tok in base_lower for tok in lowered_excludes):
            continue
        return hit
  return ""


def _build_headless_cad_env(
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
  """Constructs a subprocess environment with GDM headless OpenGL/EGL/OSMesa vars."""
  merged = dict(os.environ)
  path_entries = [p for p in merged.get("PATH", "").split(os.pathsep) if p]
  prepend_dirs: list[str] = []
  for venv_py in _discover_venv_python_candidates():
    if _is_gemcad_cad_venv_python(venv_py):
      bdir = os.path.dirname(venv_py)
      if bdir not in prepend_dirs and bdir not in path_entries:
        prepend_dirs.append(bdir)
  if os.name != "nt":
    local_bin = os.path.join(_safe_user_home_dir(), ".local", "bin")
    if (
        os.path.isdir(local_bin)
        and local_bin not in prepend_dirs
        and local_bin not in path_entries
    ):
      prepend_dirs.append(local_bin)
  if prepend_dirs:
    merged["PATH"] = os.pathsep.join([*prepend_dirs, *path_entries])

  if os.name != "nt":
    for key, val in resolve_headless_cad_env_defaults().items():
      merged.setdefault(key, val)
  else:
    merged.setdefault("OPENBLAS_NUM_THREADS", "1")
    merged.setdefault("PYTHONUTF8", "1")
    merged.setdefault("PYTHONIOENCODING", "utf-8")
  merged["PYTHONSAFEPATH"] = "1"
  merged.pop("PYTHONPATH", None)
  merged.pop("PYTHONHOME", None)
  if extra_env:
    merged.update(extra_env)
  return merged


def _wrap_headless_gui_cmd(
    cmd: Sequence[str],
) -> tuple[list[str], dict[str, str]]:
  """Wraps GUI-dependent CLI commands with `xvfb-run -a` + headless GL env on Linux."""
  env = _build_headless_cad_env()
  if os.name != "nt" and not os.environ.get("GEMCAD_NO_XVFB"):
    xvfb = safe_which("xvfb-run")
    if xvfb:
      xvfb_env = dict(env)
      xvfb_env.pop("QT_QPA_PLATFORM", None)
      xvfb_env.pop("DISPLAY", None)
      return [xvfb, "-a", "-s", "-screen 0 1280x960x24", *cmd], xvfb_env
  return list(cmd), env


def _encode_rgb_png(
    width: int,
    height: int,
    rgb_buf: bytearray | bytes,
) -> bytes:
  """Encodes a raw RGB24 framebuffer (`width * height * 3`) into valid PNG bytes."""
  stride = width * 3
  dst_stride = stride + 1
  raw_rows = bytearray(dst_stride * height)
  src_mv = memoryview(rgb_buf)
  dst_mv = memoryview(raw_rows)
  for row_idx in range(height):
    dst = row_idx * dst_stride
    dst_mv[dst] = 0  # Filter type 0 (None)
    start = row_idx * stride
    dst_mv[dst + 1 : dst + dst_stride] = src_mv[start : start + stride]

  def _chunk(tag: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
    return (
        struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)
    )

  ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
  compressed = zlib.compress(raw_rows, level=6)
  return (
      b"\x89PNG\r\n\x1a\n"
      + _chunk(b"IHDR", ihdr)
      + _chunk(b"IDAT", compressed)
      + _chunk(b"IEND", b"")
  )


def _draw_line_rgb(
    rgb: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    color: tuple[int, int, int],
) -> None:
  """Draws an integer Bresenham line onto an RGB24 buffer."""
  dx = abs(x1 - x0)
  sx = 1 if x0 < x1 else -1
  dy = -abs(y1 - y0)
  sy = 1 if y0 < y1 else -1
  err = dx + dy
  cur_x, cur_y = x0, y0
  while True:
    if 0 <= cur_x < width and 0 <= cur_y < height:
      idx = (cur_y * width + cur_x) * 3
      rgb[idx] = color[0]
      rgb[idx + 1] = color[1]
      rgb[idx + 2] = color[2]
    if cur_x == x1 and cur_y == y1:
      break
    e2 = 2 * err
    if e2 >= dy:
      err += dy
      cur_x += sx
    if e2 <= dx:
      err += dx
      cur_y += sy


def _colormap_jet(norm_val: float) -> tuple[int, int, int]:
  """Maps `[0.0, 1.0]` scalar field values to a classic CAE rainbow RGB tuple."""
  clamped = max(0.0, min(1.0, norm_val))
  r_val = max(0.0, min(1.0, 1.5 - abs(4.0 * clamped - 3.0)))
  g_val = max(0.0, min(1.0, 1.5 - abs(4.0 * clamped - 2.0)))
  b_val = max(0.0, min(1.0, 1.5 - abs(4.0 * clamped - 1.0)))
  return (int(r_val * 255), int(g_val * 255), int(b_val * 255))


_MINI_FONT_3X5: dict[str, tuple[str, ...]] = {
    "0": ("111", "101", "101", "101", "111"),
    "1": ("010", "110", "010", "010", "111"),
    "2": ("111", "001", "111", "100", "111"),
    "3": ("111", "001", "111", "001", "111"),
    "4": ("101", "101", "111", "001", "001"),
    "5": ("111", "100", "111", "001", "111"),
    "6": ("111", "100", "111", "101", "111"),
    "7": ("111", "001", "010", "010", "010"),
    "8": ("111", "101", "111", "101", "111"),
    "9": ("111", "101", "111", "001", "111"),
    ".": ("000", "000", "000", "000", "010"),
    "-": ("000", "000", "111", "000", "000"),
    "M": ("101", "111", "111", "101", "101"),
    "P": ("111", "101", "111", "100", "100"),
    "A": ("010", "101", "111", "101", "101"),
    "C": ("111", "100", "100", "100", "111"),
    " ": ("000", "000", "000", "000", "000"),
}


def _draw_mini_text_rgb(
    rgb: bytearray,
    width: int,
    height: int,
    x0: int,
    y0: int,
    text: str,
    color: tuple[int, int, int] = (25, 35, 48),
) -> None:
  """Draws tiny crisp 3x5 bitmap labels (numbers/units) onto an RGB buffer."""
  cx = x0
  for ch in text.upper():
    glyph = _MINI_FONT_3X5.get(ch)
    if glyph is not None:
      for ry, row_bits in enumerate(glyph):
        py = y0 + ry
        if 0 <= py < height:
          for rx, bit in enumerate(row_bits):
            if bit == "1":
              px = cx + rx
              if 0 <= px < width:
                off = (py * width + px) * 3
                rgb[off] = color[0]
                rgb[off + 1] = color[1]
                rgb[off + 2] = color[2]
    cx += 4


def _overlay_scalar_colorbar(
    rgb: bytearray,
    width: int,
    height: int,
    s_min: float,
    s_max: float,
    scalar_label: str = "",
) -> None:
  """Overlays a vertical CAE scalar legend (gradient bar + min/mid/max) on right edge."""
  if width < 120 or height < 90:
    return
  strip_w = 56
  x_left = width - strip_w
  bar_x0 = x_left + 4
  bar_x1 = bar_x0 + 12
  bar_y0 = 22
  bar_y1 = height - 22
  # Semi-opaque white legend panel on right margin.
  for py in range(height):
    for px in range(x_left, width):
      off = (py * width + px) * 3
      rgb[off] = 248
      rgb[off + 1] = 250
      rgb[off + 2] = 252
    off_b = (py * width + x_left) * 3
    rgb[off_b : off_b + 3] = bytes((185, 194, 206))

  bar_h = max(1, bar_y1 - bar_y0)
  for py in range(bar_y0, bar_y1 + 1):
    t = 1.0 - (py - bar_y0) / float(bar_h)
    r, g, b = _colormap_jet(t)
    for px in range(bar_x0, bar_x1):
      off = (py * width + px) * 3
      rgb[off] = r
      rgb[off + 1] = g
      rgb[off + 2] = b

  def _fmt(v: float) -> str:
    if abs(v) >= 100.0:
      return f"{v:.0f}"
    if abs(v) >= 10.0:
      return f"{v:.1f}"
    return f"{v:.2f}"

  unit = (scalar_label or "MPA").strip()[:5]
  _draw_mini_text_rgb(rgb, width, height, x_left + 4, 8, unit)
  lbl_x = bar_x1 + 3
  _draw_mini_text_rgb(rgb, width, height, lbl_x, bar_y0, _fmt(s_max))
  _draw_mini_text_rgb(
      rgb,
      width,
      height,
      lbl_x,
      (bar_y0 + bar_y1) // 2 - 2,
      _fmt(0.5 * (s_min + s_max)),
  )
  _draw_mini_text_rgb(rgb, width, height, lbl_x, bar_y1 - 4, _fmt(s_min))


def _render_multiview_triangles_png_numpy(
    sampled_tris: Sequence[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    sampled_scalars: Sequence[float] | None,
    output_png_path: str,
    panel_width: int,
    panel_height: int,
    views: Sequence[
        tuple[
            int,
            int,
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    np_mod: Any,
    scalar_label: str = "",
    sampled_colors: Sequence[tuple[int, int, int]] | None = None,
    background_rgb: tuple[int, int, int] | None = None,
    grid_cols: int = 2,
    grid_rows: int = 2,
    fixed_center_mm: tuple[float, float, float] | None = None,
    fixed_span_mm: float | None = None,
) -> str:
  """Vectorized NumPy multiview/single-view Z-buffer rasterizer."""
  total_w = panel_width * max(1, int(grid_cols))
  total_h = panel_height * max(1, int(grid_rows))
  rgb_img = np_mod.empty((total_h, total_w, 3), dtype=np_mod.uint8)
  if background_rgb is not None:
    rgb_img[:, :, 0] = int(background_rgb[0])
    rgb_img[:, :, 1] = int(background_rgb[1])
    rgb_img[:, :, 2] = int(background_rgb[2])
  else:
    py_rows = np_mod.arange(total_h, dtype=np_mod.int32)
    bg_shades = (
        246 - (12 * (py_rows % panel_height)) // max(1, panel_height)
    ).astype(np_mod.uint8)
    rgb_img[:, :, 0] = (bg_shades - 4)[:, None]
    rgb_img[:, :, 1] = (bg_shades - 2)[:, None]
    rgb_img[:, :, 2] = (bg_shades + 2)[:, None]
  if grid_cols > 1:
    for c_idx in range(1, grid_cols):
      rgb_img[:, c_idx * panel_width] = (195, 202, 212)
  if grid_rows > 1:
    for r_idx in range(1, grid_rows):
      rgb_img[r_idx * panel_height, :] = (195, 202, 212)

  tris_arr = np_mod.asarray(sampled_tris, dtype=np_mod.float64)
  if tris_arr.ndim == 3 and tris_arr.shape[0] > 0:
    p0 = tris_arr[:, 0, :]
    p1 = tris_arr[:, 1, :]
    p2 = tris_arr[:, 2, :]
    normals = np_mod.cross(p1 - p0, p2 - p0)
    nlen = np_mod.linalg.norm(normals, axis=1)
    valid = nlen > 1e-14
  else:
    valid = np_mod.zeros((0,), dtype=bool)
    normals = np_mod.zeros((0, 3), dtype=np_mod.float64)
    nlen = np_mod.zeros((0,), dtype=np_mod.float64)

  wireframe_edges: list[tuple[int, int, int, int]] = []
  if np_mod.any(valid):
    tris_v = tris_arr[valid]
    unit_normals = normals[valid] / nlen[valid, None]
    if sampled_scalars is not None:
      sc_all = np_mod.asarray(sampled_scalars, dtype=np_mod.float64)
      s_min = float(sc_all.min()) if sc_all.size > 0 else 0.0
      s_max = float(sc_all.max()) if sc_all.size > 0 else 1.0
      s_span = (s_max - s_min) if (s_max - s_min) > 1e-12 else 1.0
      norm_v = np_mod.clip((sc_all[valid] - s_min) / s_span, 0.0, 1.0)
      r_f = np_mod.clip(1.5 - np_mod.abs(4.0 * norm_v - 3.0), 0.0, 1.0)
      g_f = np_mod.clip(1.5 - np_mod.abs(4.0 * norm_v - 2.0), 0.0, 1.0)
      b_f = np_mod.clip(1.5 - np_mod.abs(4.0 * norm_v - 1.0), 0.0, 1.0)
      base_colors = np_mod.stack(
          (
              (r_f * 255.0).astype(np_mod.int32),
              (g_f * 255.0).astype(np_mod.int32),
              (b_f * 255.0).astype(np_mod.int32),
          ),
          axis=1,
      ).astype(np_mod.float64)
    elif sampled_colors is not None and len(sampled_colors) == len(
        sampled_tris
    ):
      base_colors = np_mod.asarray(sampled_colors, dtype=np_mod.float64)[valid]
    else:
      base_colors = np_mod.array([[78.0, 134.0, 198.0]], dtype=np_mod.float64)

    light_vec = np_mod.array([0.38, -0.45, 0.81], dtype=np_mod.float64)
    px_centers = np_mod.arange(panel_width, dtype=np_mod.float64) + 0.5
    py_centers = np_mod.arange(panel_height, dtype=np_mod.float64) + 0.5
    draw_wireframe = int(tris_v.shape[0]) <= 6000

    for q_col, q_row, b_right, b_up, b_depth in views:
      ox = q_col * panel_width
      oy = q_row * panel_height
      basis = np_mod.array([b_right, b_up, b_depth], dtype=np_mod.float64)
      uvd = tris_v @ basis.T
      u_all = uvd[:, :, 0]
      v_all = uvd[:, :, 1]
      d_all = uvd[:, :, 2]

      if (
          fixed_center_mm is not None
          and fixed_span_mm is not None
          and fixed_span_mm > 1e-6
      ):
        c_uv = np_mod.asarray(fixed_center_mm, dtype=np_mod.float64) @ basis.T
        cu = float(c_uv[0])
        cv = float(c_uv[1])
        scale = min(panel_width * 0.78, panel_height * 0.78) / float(
            fixed_span_mm
        )
      else:
        u_min = float(u_all.min())
        u_max = float(u_all.max())
        v_min = float(v_all.min())
        v_max = float(v_all.max())
        span_u = max(1e-6, u_max - u_min)
        span_v = max(1e-6, v_max - v_min)
        scale = min(
            (panel_width * 0.80) / span_u, (panel_height * 0.80) / span_v
        )
        cu = 0.5 * (u_min + u_max)
        cv = 0.5 * (v_min + v_max)
      pcx = panel_width * 0.5
      pcy = panel_height * 0.5

      vn = unit_normals @ basis.T
      lambert = np_mod.abs(vn @ light_vec)
      intensity = 0.34 + 0.66 * np_mod.minimum(1.0, lambert)
      col_rgb = np_mod.minimum(
          255, (base_colors * intensity[:, None]).astype(np_mod.int32)
      ).astype(np_mod.uint8)

      sx = pcx + (u_all - cu) * scale
      sy = pcy - (v_all - cv) * scale
      sx0, sx1, sx2 = sx[:, 0], sx[:, 1], sx[:, 2]
      sy0, sy1, sy2 = sy[:, 0], sy[:, 1], sy[:, 2]
      sz0, sz1, sz2 = d_all[:, 0], d_all[:, 1], d_all[:, 2]

      denom = (sy1 - sy2) * (sx0 - sx2) + (sx2 - sx1) * (sy0 - sy2)
      min_px = np_mod.maximum(
          0,
          np_mod.floor(np_mod.minimum(np_mod.minimum(sx0, sx1), sx2)).astype(
              np_mod.int32
          ),
      )
      max_px = np_mod.minimum(
          panel_width - 1,
          np_mod.ceil(np_mod.maximum(np_mod.maximum(sx0, sx1), sx2)).astype(
              np_mod.int32
          ),
      )
      min_py = np_mod.maximum(
          0,
          np_mod.floor(np_mod.minimum(np_mod.minimum(sy0, sy1), sy2)).astype(
              np_mod.int32
          ),
      )
      max_py = np_mod.minimum(
          panel_height - 1,
          np_mod.ceil(np_mod.maximum(np_mod.maximum(sy0, sy1), sy2)).astype(
              np_mod.int32
          ),
      )
      keep = (
          (np_mod.abs(denom) >= 1e-6) & (max_px >= min_px) & (max_py >= min_py)
      )
      if not np_mod.any(keep):
        continue

      kept_idx = np_mod.flatnonzero(keep)
      bw = max_px[kept_idx] - min_px[kept_idx] + 1
      bh = max_py[kept_idx] - min_py[kept_idx] + 1
      bb_area = bw.astype(np_mod.int64) * bh.astype(np_mod.int64)
      is_small = bb_area <= 256

      panel_z = np_mod.full(
          (panel_height, panel_width), -1e30, dtype=np_mod.float64
      )
      panel_rgb = rgb_img[oy : oy + panel_height, ox : ox + panel_width]
      panel_z_flat = panel_z.ravel()

      # Batch-rasterize all small/medium triangles (bbox area <= 256 px) with
      # zero padding using exact np.repeat pixel expansion in bounded chunks.
      small_sel = np_mod.flatnonzero(is_small)
      if small_sel.size > 0:
        small_idx = kept_idx[small_sel]
        small_bw = bw[small_sel].astype(np_mod.int32)
        small_area = bb_area[small_sel].astype(np_mod.int64)
        small_inv_d = 1.0 / denom[small_idx]
        chunk_start = 0
        n_small = int(small_idx.size)
        vis_small_tris: list[Any] = []
        while chunk_start < n_small:
          # Cap each vectorized chunk at ~250k candidate pixels (~12 MB peak).
          rem_cum = np_mod.cumsum(small_area[chunk_start:])
          take = int(np_mod.searchsorted(rem_cum, 250000, side="right"))
          if take <= 0:
            take = 1
          chunk_end = min(n_small, chunk_start + take)
          c_idx = small_idx[chunk_start:chunk_end]
          c_bw = small_bw[chunk_start:chunk_end]
          c_cnt = small_area[chunk_start:chunk_end]
          c_inv_d = small_inv_d[chunk_start:chunk_end]
          total_cand = int(c_cnt.sum())
          tri_loc = np_mod.repeat(
              np_mod.arange(chunk_end - chunk_start, dtype=np_mod.int32), c_cnt
          )
          starts = np_mod.cumsum(c_cnt) - c_cnt
          loc_off = np_mod.arange(
              total_cand, dtype=np_mod.int64
          ) - np_mod.repeat(starts, c_cnt)
          row_w = c_bw[tri_loc].astype(np_mod.int64)
          dy_loc, dx_loc = np_mod.divmod(loc_off, row_w)
          orig_t = c_idx[tri_loc]
          gx = min_px[orig_t].astype(np_mod.int64) + dx_loc
          gy = min_py[orig_t].astype(np_mod.int64) + dy_loc

          dx_s = (gx.astype(np_mod.float64) + 0.5) - sx2[orig_t]
          dy_s = (gy.astype(np_mod.float64) + 0.5) - sy2[orig_t]
          inv_d_s = c_inv_d[tri_loc]
          w0_s = (
              (sy1[orig_t] - sy2[orig_t]) * dx_s
              + (sx2[orig_t] - sx1[orig_t]) * dy_s
          ) * inv_d_s
          w1_s = (
              (sy2[orig_t] - sy0[orig_t]) * dx_s
              + (sx0[orig_t] - sx2[orig_t]) * dy_s
          ) * inv_d_s
          w2_s = 1.0 - w0_s - w1_s
          hit = (w0_s >= 0.0) & (w1_s >= 0.0) & (w2_s >= 0.0)
          if np_mod.any(hit):
            h_t = orig_t[hit]
            h_w0 = w0_s[hit]
            h_w1 = w1_s[hit]
            h_w2 = w2_s[hit]
            hit_z = h_w0 * sz0[h_t] + h_w1 * sz1[h_t] + h_w2 * sz2[h_t]
            h_gx = gx[hit]
            h_gy = gy[hit]
            hit_pix = h_gy * panel_width + h_gx
            closer = hit_z > panel_z_flat[hit_pix]
            if np_mod.any(closer):
              hit_z = hit_z[closer]
              hit_pix = hit_pix[closer]
              h_gx = h_gx[closer]
              h_gy = h_gy[closer]
              h_t = h_t[closer]
              lex = np_mod.lexsort((hit_z, hit_pix))
              pix_sorted = hit_pix[lex]
              win_mask = np_mod.empty(pix_sorted.size, dtype=bool)
              win_mask[:-1] = pix_sorted[:-1] != pix_sorted[1:]
              win_mask[-1] = True
              win_lex = lex[win_mask]
              win_pix = hit_pix[win_lex]
              panel_z_flat[win_pix] = hit_z[win_lex]
              win_tri_orig = h_t[win_lex]
              panel_rgb[h_gy[win_lex], h_gx[win_lex]] = col_rgb[win_tri_orig]
              if draw_wireframe:
                vis_small_tris.append(np_mod.unique(win_tri_orig))
          chunk_start = chunk_end

        if draw_wireframe and vis_small_tris:
          vis_all = np_mod.unique(np_mod.concatenate(vis_small_tris))
          for ti in vis_all.tolist():
            ix0, iy0 = ox + int(sx0[ti]), oy + int(sy0[ti])
            ix1, iy1 = ox + int(sx1[ti]), oy + int(sy1[ti])
            ix2, iy2 = ox + int(sx2[ti]), oy + int(sy2[ti])
            wireframe_edges.append((ix0, iy0, ix1, iy1))
            wireframe_edges.append((ix1, iy1, ix2, iy2))
            wireframe_edges.append((ix2, iy2, ix0, iy0))

      # Rasterize remaining larger triangles front-to-back with early-Z culling.
      large_idx = kept_idx[~is_small]
      if large_idx.size > 0:
        tri_max_z = np_mod.maximum(np_mod.maximum(sz0, sz1), sz2)
        order = large_idx[np_mod.argsort(-tri_max_z[large_idx])]

        sx0_l = sx0[order].tolist()
        sy0_l = sy0[order].tolist()
        sx1_l = sx1[order].tolist()
        sy1_l = sy1[order].tolist()
        sx2_l = sx2[order].tolist()
        sy2_l = sy2[order].tolist()
        sz0_l = sz0[order].tolist()
        sz1_l = sz1[order].tolist()
        sz2_l = sz2[order].tolist()
        inv_d_l = (1.0 / denom[order]).tolist()
        min_px_l = min_px[order].tolist()
        max_px_l = max_px[order].tolist()
        min_py_l = min_py[order].tolist()
        max_py_l = max_py[order].tolist()
        max_z_l = tri_max_z[order].tolist()
        cols_arr = col_rgb[order]

        for i in range(len(sx0_l)):
          x0 = min_px_l[i]
          x1 = max_px_l[i] + 1
          y0 = min_py_l[i]
          y1 = max_py_l[i] + 1
          z_slice = panel_z[y0:y1, x0:x1]
          if max_z_l[i] <= float(z_slice.min()):
            continue

          tx0, ty0 = sx0_l[i], sy0_l[i]
          tx1, ty1 = sx1_l[i], sy1_l[i]
          tx2, ty2 = sx2_l[i], sy2_l[i]
          inv_d = inv_d_l[i]

          dx = px_centers[x0:x1] - tx2
          dy = py_centers[y0:y1] - ty2
          w0 = ((ty1 - ty2) * dx[None, :] + (tx2 - tx1) * dy[:, None]) * inv_d
          w1 = ((ty2 - ty0) * dx[None, :] + (tx0 - tx2) * dy[:, None]) * inv_d
          w2 = 1.0 - w0 - w1
          mask = (w0 >= 0.0) & (w1 >= 0.0) & (w2 >= 0.0)
          if not mask.any():
            continue
          z_vals = w0 * sz0_l[i] + w1 * sz1_l[i] + w2 * sz2_l[i]
          upd = mask & (z_vals > z_slice)
          if upd.any():
            z_slice[upd] = z_vals[upd]
            panel_rgb[y0:y1, x0:x1][upd] = cols_arr[i]
            if draw_wireframe:
              ix0, iy0 = ox + int(tx0), oy + int(ty0)
              ix1, iy1 = ox + int(tx1), oy + int(ty1)
              ix2, iy2 = ox + int(tx2), oy + int(ty2)
              wireframe_edges.append((ix0, iy0, ix1, iy1))
              wireframe_edges.append((ix1, iy1, ix2, iy2))
              wireframe_edges.append((ix2, iy2, ix0, iy0))

  if wireframe_edges or sampled_scalars is not None:
    rgb_bytes = bytearray(rgb_img.tobytes())
    if wireframe_edges:
      edge_col = (42, 58, 78)
      for x0, y0, x1, y1 in wireframe_edges:
        _draw_line_rgb(rgb_bytes, total_w, total_h, x0, y0, x1, y1, edge_col)
    if sampled_scalars:
      _overlay_scalar_colorbar(
          rgb_bytes,
          total_w,
          total_h,
          float(min(sampled_scalars)),
          float(max(sampled_scalars)),
          scalar_label=scalar_label,
      )
    pathlib.Path(output_png_path).write_bytes(
        _encode_rgb_png(total_w, total_h, rgb_bytes)
    )
  else:
    pathlib.Path(output_png_path).write_bytes(
        _encode_rgb_png(total_w, total_h, rgb_img.tobytes())
    )
  return output_png_path


def render_multiview_triangles_png(
    triangles: Sequence[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    output_png_path: str,
    scalar_per_tri: Sequence[float] | None = None,
    panel_width: int = 320,
    panel_height: int = 240,
    scalar_label: str = "",
    colors_per_tri: Sequence[tuple[int, int, int]] | None = None,
    background_rgb: tuple[int, int, int] | None = None,
    views_override: (
        Sequence[
            tuple[
                int,
                int,
                tuple[float, float, float],
                tuple[float, float, float],
                tuple[float, float, float],
            ]
        ]
        | None
    ) = None,
    grid_cols: int = 2,
    grid_rows: int = 2,
    fixed_center_mm: tuple[float, float, float] | None = None,
    fixed_span_mm: float | None = None,
) -> str:
  """Renders a 2x2 orthographic + isometric (or custom single-view) Z-buffered PNG.

  Args:
    triangles: Sequence of 3D `(v0, v1, v2)` triangles extracted from a real CAD
      `.STL`, OpenCASCADE tessellation, or Gmsh/CalculiX FEA boundary mesh.
    output_png_path: Target filesystem path for the output `.png`.
    scalar_per_tri: Optional per-triangle CAE scalar value (e.g. von Mises MPa)
      for contour coloring; when None, renders per-triangle RGB colors or
      engineering metallic shading.
    panel_width: Pixel width of each view panel.
    panel_height: Pixel height of each view panel.
    scalar_label: Optional colorbar label for CAE scalar contour plots.
    colors_per_tri: Optional per-triangle `(r, g, b)` 0..255 base colors (e.g.,
      preserved from STEP/XCAF part colors).
    background_rgb: Optional solid `(r, g, b)` background color (e.g. `(255,
      255, 255)` for pure-white Google Slides frames).
    views_override: Optional custom camera view basis list overriding the
      default 2x2 orthographic + isometric layout.
    grid_cols: Number of panel columns (default 2; pass 1 for single-view).
    grid_rows: Number of panel rows (default 2; pass 1 for single-view).
    fixed_center_mm: Optional fixed 3D framing center in mm (prevents camera
      jitter across animation frames).
    fixed_span_mm: Optional fixed 3D framing span in mm.

  Returns:
    `output_png_path` once written, or empty string if `triangles` is empty.
  """
  if not triangles:
    return ""

  # Decimate solely for rasterization speed if mesh has > 20k faces.
  stride = max(1, len(triangles) // 20000)
  sampled_tris = triangles[::stride]
  sampled_scalars = (
      scalar_per_tri[::stride] if scalar_per_tri is not None else None
  )
  sampled_colors = (
      colors_per_tri[::stride]
      if (colors_per_tri is not None and len(colors_per_tri) == len(triangles))
      else None
  )

  iso_c = math.cos(math.radians(35.264))
  iso_s = math.sin(math.radians(35.264))
  r45 = math.sqrt(0.5)

  if views_override is not None:
    views = tuple(views_override)
  else:
    views = (
        # (quadrant_col, quadrant_row, basis_right, basis_up, basis_depth)
        (0, 0, (1.0, 0.0, 0.0), (0.0, 0.0, 1.0), (0.0, -1.0, 0.0)),  # FRONT
        (1, 0, (1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)),  # TOP
        (0, 1, (0.0, 1.0, 0.0), (0.0, 0.0, 1.0), (1.0, 0.0, 0.0)),  # RIGHT
        (
            1,
            1,
            (r45, r45, 0.0),
            (-r45 * iso_s, r45 * iso_s, iso_c),
            (r45 * iso_c, -r45 * iso_c, iso_s),
        ),  # ISOMETRIC
    )

  np_mod = _try_import_numpy()
  if np_mod is not None:
    return _render_multiview_triangles_png_numpy(
        sampled_tris=sampled_tris,
        sampled_scalars=sampled_scalars,
        output_png_path=output_png_path,
        panel_width=panel_width,
        panel_height=panel_height,
        views=views,
        np_mod=np_mod,
        scalar_label=scalar_label,
        sampled_colors=sampled_colors,
        background_rgb=background_rgb,
        grid_cols=grid_cols,
        grid_rows=grid_rows,
        fixed_center_mm=fixed_center_mm,
        fixed_span_mm=fixed_span_mm,
    )

  eff_cols = max(1, int(grid_cols))
  eff_rows = max(1, int(grid_rows))
  total_w = panel_width * eff_cols
  total_h = panel_height * eff_rows
  rgb = bytearray(total_w * total_h * 3)

  # Subtle light-slate engineering background (or solid RGB) + panel dividers.
  row_bytes_len = total_w * 3
  if background_rgb is not None:
    bg_row = (
        bytes((
            int(background_rgb[0]),
            int(background_rgb[1]),
            int(background_rgb[2]),
        ))
        * total_w
    )
    for py in range(total_h):
      row_off = py * row_bytes_len
      rgb[row_off : row_off + row_bytes_len] = bg_row
  else:
    denom_h = max(1, panel_height)
    for py in range(total_h):
      bg_shade = 246 - int(12 * (py % panel_height) / denom_h)
      row_off = py * row_bytes_len
      rgb[row_off : row_off + row_bytes_len] = (
          bytes((bg_shade - 4, bg_shade - 2, bg_shade + 2)) * total_w
      )
  div_px = bytes((195, 202, 212))
  if eff_cols > 1:
    for c_idx in range(1, eff_cols):
      cx_div = c_idx * panel_width
      for py in range(total_h):
        off = (py * total_w + cx_div) * 3
        rgb[off : off + 3] = div_px
  if eff_rows > 1:
    for r_idx in range(1, eff_rows):
      div_row_off = r_idx * panel_height * row_bytes_len
      rgb[div_row_off : div_row_off + row_bytes_len] = div_px * total_w

  s_min = min(sampled_scalars) if sampled_scalars else 0.0
  s_max = max(sampled_scalars) if sampled_scalars else 1.0
  s_span = (s_max - s_min) if (s_max - s_min) > 1e-12 else 1.0

  # Precompute unit face normals and base colors once across all views.
  sqrt = math.sqrt
  pre_tris: list[
      tuple[
          tuple[float, float, float],
          tuple[float, float, float],
          tuple[float, float, float],
          float,
          float,
          float,
          tuple[int, int, int],
      ]
  ] = []
  for idx, (p0, p1, p2) in enumerate(sampled_tris):
    e1x = p1[0] - p0[0]
    e1y = p1[1] - p0[1]
    e1z = p1[2] - p0[2]
    e2x = p2[0] - p0[0]
    e2y = p2[1] - p0[1]
    e2z = p2[2] - p0[2]
    nx = e1y * e2z - e1z * e2y
    ny = e1z * e2x - e1x * e2z
    nz = e1x * e2y - e1y * e2x
    nlen = sqrt(nx * nx + ny * ny + nz * nz)
    if nlen <= 1e-14:
      continue
    inv_n = 1.0 / nlen
    if sampled_scalars is not None:
      base_col = _colormap_jet((sampled_scalars[idx] - s_min) / s_span)
    elif sampled_colors is not None:
      base_col = sampled_colors[idx]
    else:
      base_col = (78, 134, 198)
    pre_tris.append((p0, p1, p2, nx * inv_n, ny * inv_n, nz * inv_n, base_col))

  lx, ly, lz = 0.38, -0.45, 0.81
  floor = math.floor
  ceil = math.ceil
  tile_shift = 4  # 16x16 coarse Z tiles for early-Z occlusion culling
  tile_sz = 16
  tiles_x = (panel_width + tile_sz - 1) >> tile_shift
  tiles_y = (panel_height + tile_sz - 1) >> tile_shift
  draw_wireframe = len(pre_tris) <= 6000
  edge_col = (42, 58, 78)

  for q_col, q_row, b_right, b_up, b_depth in views:
    if not pre_tris:
      continue
    ox = q_col * panel_width
    oy = q_row * panel_height
    br0, br1, br2 = b_right
    bu0, bu1, bu2 = b_up
    bd0, bd1, bd2 = b_depth

    proj_tris: list[
        tuple[
            float,
            float,
            float,
            float,
            float,
            float,
            float,
            float,
            float,
            float,
            int,
            int,
            int,
        ]
    ] = []
    u_min = 1e30
    u_max = -1e30
    v_min = 1e30
    v_max = -1e30

    for p0, p1, p2, nx, ny, nz, (base_r, base_g, base_b) in pre_tris:
      u0 = p0[0] * br0 + p0[1] * br1 + p0[2] * br2
      v0 = p0[0] * bu0 + p0[1] * bu1 + p0[2] * bu2
      d0 = p0[0] * bd0 + p0[1] * bd1 + p0[2] * bd2
      u1 = p1[0] * br0 + p1[1] * br1 + p1[2] * br2
      v1 = p1[0] * bu0 + p1[1] * bu1 + p1[2] * bu2
      d1 = p1[0] * bd0 + p1[1] * bd1 + p1[2] * bd2
      u2 = p2[0] * br0 + p2[1] * br1 + p2[2] * br2
      v2 = p2[0] * bu0 + p2[1] * bu1 + p2[2] * bu2
      d2 = p2[0] * bd0 + p2[1] * bd1 + p2[2] * bd2
      if u0 < u_min:
        u_min = u0
      if u1 < u_min:
        u_min = u1
      if u2 < u_min:
        u_min = u2
      if u0 > u_max:
        u_max = u0
      if u1 > u_max:
        u_max = u1
      if u2 > u_max:
        u_max = u2
      if v0 < v_min:
        v_min = v0
      if v1 < v_min:
        v_min = v1
      if v2 < v_min:
        v_min = v2
      if v0 > v_max:
        v_max = v0
      if v1 > v_max:
        v_max = v1
      if v2 > v_max:
        v_max = v2

      vn_x = nx * br0 + ny * br1 + nz * br2
      vn_y = nx * bu0 + ny * bu1 + nz * bu2
      vn_z = nx * bd0 + ny * bd1 + nz * bd2
      lambert = abs(vn_x * lx + vn_y * ly + vn_z * lz)
      intensity = 0.34 + 0.66 * (1.0 if lambert > 1.0 else lambert)
      cr = int(base_r * intensity)
      cg = int(base_g * intensity)
      cb = int(base_b * intensity)
      max_d = d0 if d0 >= d1 else d1
      if d2 > max_d:
        max_d = d2
      proj_tris.append((
          max_d,
          u0,
          v0,
          d0,
          u1,
          v1,
          d1,
          u2,
          v2,
          d2,
          255 if cr > 255 else cr,
          255 if cg > 255 else cg,
          255 if cb > 255 else cb,
      ))

    proj_tris.sort(key=lambda t: t[0], reverse=True)

    if (
        fixed_center_mm is not None
        and fixed_span_mm is not None
        and fixed_span_mm > 1e-6
    ):
      cu = (
          fixed_center_mm[0] * br0
          + fixed_center_mm[1] * br1
          + fixed_center_mm[2] * br2
      )
      cv = (
          fixed_center_mm[0] * bu0
          + fixed_center_mm[1] * bu1
          + fixed_center_mm[2] * bu2
      )
      scale = min(panel_width * 0.78, panel_height * 0.78) / float(
          fixed_span_mm
      )
    else:
      span_u = max(1e-6, u_max - u_min)
      span_v = max(1e-6, v_max - v_min)
      scale = min((panel_width * 0.80) / span_u, (panel_height * 0.80) / span_v)
      cu = 0.5 * (u_min + u_max)
      cv = 0.5 * (v_min + v_max)
    pcx = panel_width * 0.5
    pcy = panel_height * 0.5

    panel_z = [-1e30] * (panel_width * panel_height)
    tile_min_z = [-1e30] * (tiles_x * tiles_y)
    tile_dirty = [False] * (tiles_x * tiles_y)
    max_x_bound = panel_width - 1
    max_y_bound = panel_height - 1

    for max_d, u0, v0, z0, u1, v1, z1, u2, v2, z2, cr, cg, cb in proj_tris:
      sx0 = pcx + (u0 - cu) * scale
      sy0 = pcy - (v0 - cv) * scale
      sx1 = pcx + (u1 - cu) * scale
      sy1 = pcy - (v1 - cv) * scale
      sx2 = pcx + (u2 - cu) * scale
      sy2 = pcy - (v2 - cv) * scale

      x_lo_f = sx0 if sx0 < sx1 else sx1
      if sx2 < x_lo_f:
        x_lo_f = sx2
      x_hi_f = sx0 if sx0 > sx1 else sx1
      if sx2 > x_hi_f:
        x_hi_f = sx2
      y_lo_f = sy0 if sy0 < sy1 else sy1
      if sy2 < y_lo_f:
        y_lo_f = sy2
      y_hi_f = sy0 if sy0 > sy1 else sy1
      if sy2 > y_hi_f:
        y_hi_f = sy2

      min_px = floor(x_lo_f)
      if min_px < 0:
        min_px = 0
      max_px = ceil(x_hi_f)
      if max_px > max_x_bound:
        max_px = max_x_bound
      min_py = floor(y_lo_f)
      if min_py < 0:
        min_py = 0
      max_py = ceil(y_hi_f)
      if max_py > max_y_bound:
        max_py = max_y_bound
      if max_px < min_px or max_py < min_py:
        continue

      denom = (sy1 - sy2) * (sx0 - sx2) + (sx2 - sx1) * (sy0 - sy2)
      if -1e-6 < denom < 1e-6:
        continue

      tx0 = min_px >> tile_shift
      tx1 = max_px >> tile_shift
      ty0 = min_py >> tile_shift
      ty1 = max_py >> tile_shift
      if (tx1 - tx0 + 1) * (ty1 - ty0 + 1) >= 2:
        occluded = True
        for ty in range(ty0, ty1 + 1):
          trow = ty * tiles_x
          for tx in range(tx0, tx1 + 1):
            tidx = trow + tx
            if tile_dirty[tidx]:
              y_s = ty << tile_shift
              y_e = min(panel_height, y_s + tile_sz)
              x_s = tx << tile_shift
              x_e = min(panel_width, x_s + tile_sz)
              tmin = 1e30
              for r_y in range(y_s, y_e):
                row_b = r_y * panel_width
                rm = min(panel_z[row_b + x_s : row_b + x_e])
                if rm < tmin:
                  tmin = rm
              tile_min_z[tidx] = tmin
              tile_dirty[tidx] = False
            if max_d > tile_min_z[tidx]:
              occluded = False
              break
          if not occluded:
            break
        if occluded:
          continue

      inv_denom = 1.0 / denom
      a0 = (sy1 - sy2) * inv_denom
      b0 = (sx2 - sx1) * inv_denom
      c0 = -(a0 * sx2 + b0 * sy2)
      a1 = (sy2 - sy0) * inv_denom
      b1 = (sx0 - sx2) * inv_denom
      c1 = -(a1 * sx2 + b1 * sy2)
      a2 = -(a0 + a1)
      b2 = -(b0 + b1)
      c2 = 1.0 - c0 - c1
      dz_dx = a0 * z0 + a1 * z1 + a2 * z2

      any_upd = False
      for py in range(min_py, max_py + 1):
        pyc = py + 0.5
        r0 = b0 * pyc + c0
        r1 = b1 * pyc + c1
        r2 = b2 * pyc + c2
        x_start = min_px + 0.5
        x_end = max_px + 0.5
        if a0 > 0.0:
          v_lim = -r0 / a0
          if v_lim > x_start:
            x_start = v_lim
        elif a0 < 0.0:
          v_lim = -r0 / a0
          if v_lim < x_end:
            x_end = v_lim
        elif r0 < 0.0:
          continue
        if a1 > 0.0:
          v_lim = -r1 / a1
          if v_lim > x_start:
            x_start = v_lim
        elif a1 < 0.0:
          v_lim = -r1 / a1
          if v_lim < x_end:
            x_end = v_lim
        elif r1 < 0.0:
          continue
        if a2 > 0.0:
          v_lim = -r2 / a2
          if v_lim > x_start:
            x_start = v_lim
        elif a2 < 0.0:
          v_lim = -r2 / a2
          if v_lim < x_end:
            x_end = v_lim
        elif r2 < 0.0:
          continue
        px0 = ceil(x_start - 0.5 - 1e-9)
        px1 = floor(x_end - 0.5 + 1e-9)
        if px0 < min_px:
          px0 = min_px
        if px1 > max_px:
          px1 = max_px
        if px1 < px0:
          continue
        pxc0 = px0 + 0.5
        w0 = a0 * pxc0 + r0
        w1 = a1 * pxc0 + r1
        z_val = w0 * z0 + w1 * z1 + (1.0 - w0 - w1) * z2
        z_row = py * panel_width
        rgb_row = ((oy + py) * total_w + ox) * 3
        for px in range(px0, px1 + 1):
          z_idx = z_row + px
          if z_val > panel_z[z_idx]:
            panel_z[z_idx] = z_val
            ro = rgb_row + px * 3
            rgb[ro] = cr
            rgb[ro + 1] = cg
            rgb[ro + 2] = cb
            any_upd = True
          z_val += dz_dx

      if any_upd:
        for ty in range(ty0, ty1 + 1):
          trow = ty * tiles_x
          for tx in range(tx0, tx1 + 1):
            tile_dirty[trow + tx] = True
        if draw_wireframe:
          ix0, iy0 = ox + int(sx0), oy + int(sy0)
          ix1, iy1 = ox + int(sx1), oy + int(sy1)
          ix2, iy2 = ox + int(sx2), oy + int(sy2)
          _draw_line_rgb(rgb, total_w, total_h, ix0, iy0, ix1, iy1, edge_col)
          _draw_line_rgb(rgb, total_w, total_h, ix1, iy1, ix2, iy2, edge_col)
          _draw_line_rgb(rgb, total_w, total_h, ix2, iy2, ix0, iy0, edge_col)

  if sampled_scalars:
    _overlay_scalar_colorbar(
        rgb, total_w, total_h, s_min, s_max, scalar_label=scalar_label
    )
  pathlib.Path(output_png_path).write_bytes(
      _encode_rgb_png(total_w, total_h, rgb)
  )
  return output_png_path


def _camera_basis_from_az_el(azimuth_deg: float, elevation_deg: float) -> tuple[
    tuple[float, float, float],
    tuple[float, float, float],
    tuple[float, float, float],
]:
  """Computes orthonormal `(right, up, depth)` basis for a camera at `(az, el)`."""
  az = math.radians(float(azimuth_deg))
  el = math.radians(max(-85.0, min(85.0, float(elevation_deg))))
  # Camera positioned at (cos(el)*sin(az), -cos(el)*cos(az), sin(el)).
  depth = (
      math.cos(el) * math.sin(az),
      -math.cos(el) * math.cos(az),
      math.sin(el),
  )
  right = (math.cos(az), math.sin(az), 0.0)
  # up = depth x right (orthonormal, pointing upward toward +Z).
  ux = depth[1] * right[2] - depth[2] * right[1]
  uy = depth[2] * right[0] - depth[0] * right[2]
  uz = depth[0] * right[1] - depth[1] * right[0]
  ulen = math.sqrt(ux * ux + uy * uy + uz * uz) or 1.0
  up = (ux / ulen, uy / ulen, uz / ulen)
  return right, up, depth


def render_single_view_triangles_png(
    triangles: Sequence[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    output_png_path: str,
    *,
    width: int = 480,
    height: int = 360,
    azimuth_deg: float = 38.0,
    elevation_deg: float = 28.0,
    colors_per_tri: Sequence[tuple[int, int, int]] | None = None,
    background_rgb: tuple[int, int, int] = (255, 255, 255),
    fixed_center_mm: tuple[float, float, float] | None = None,
    fixed_span_mm: float | None = None,
) -> str:
  """Renders a single-camera Z-buffered PNG frame (slide-ready animation helper)."""
  b_right, b_up, b_depth = _camera_basis_from_az_el(azimuth_deg, elevation_deg)
  return render_multiview_triangles_png(
      triangles=triangles,
      output_png_path=output_png_path,
      panel_width=max(64, int(width)),
      panel_height=max(64, int(height)),
      colors_per_tri=colors_per_tri,
      background_rgb=background_rgb,
      views_override=((0, 0, b_right, b_up, b_depth),),
      grid_cols=1,
      grid_rows=1,
      fixed_center_mm=fixed_center_mm,
      fixed_span_mm=fixed_span_mm,
  )


def _build_stl_metrology_meta(
    *,
    stl_format: str,
    triangle_count: int,
    unique_vertex_count: int | None,
    signed_vol6: float,
    area_sum: float,
    bounds: tuple[float, float, float, float, float, float],
    check_topology: bool,
    boundary_edges: int,
    non_manifold_edges: int,
    is_watertight: bool | None,
) -> dict[str, Any]:
  """Formats STL geometry and half-edge topology metrology into a dict."""
  x_min, y_min, z_min, x_max, y_max, z_max = bounds
  out_meta: dict[str, Any] = {
      "stl_format": stl_format,
      "triangle_count": triangle_count,
      "unique_vertex_count": unique_vertex_count if check_topology else None,
      "volume_mm3": round(abs(signed_vol6) / 6.0, 6),
      "surface_area_mm2": round(area_sum, 6),
      "bounding_box_mm": {
          "x_min": round(x_min, 6),
          "y_min": round(y_min, 6),
          "z_min": round(z_min, 6),
          "x_max": round(x_max, 6),
          "y_max": round(y_max, 6),
          "z_max": round(z_max, 6),
          "size_xyz": [
              round(x_max - x_min, 6),
              round(y_max - y_min, 6),
              round(z_max - z_min, 6),
          ],
      },
      "boundary_half_edges": boundary_edges if check_topology else None,
      "non_manifold_half_edges": non_manifold_edges if check_topology else None,
      "is_watertight": is_watertight if check_topology else None,
      "is_manifold": is_watertight if check_topology else None,
  }
  if not check_topology:
    out_meta["watertightness_check_skipped"] = True
    out_meta["skip_reason"] = (
        f"High STL triangle count ({triangle_count} > 150000); skipped"
        " half-edge topology check to preserve interactive latency."
    )
  return out_meta


def _parse_binary_stl_metrology_numpy(
    raw: bytes,
    tri_count_hdr: int,
    np_mod: Any,
) -> tuple[
    list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    dict[str, Any],
]:
  """Vectorized NumPy binary STL parser and exact mesh metrology."""
  if tri_count_hdr == 0:
    return [], {
        "triangle_count": 0,
        "volume_mm3": 0.0,
        "surface_area_mm2": 0.0,
        "is_watertight": False,
    }

  stl_dtype = np_mod.dtype([
      ("normal", "<3f4"),
      ("v0", "<3f4"),
      ("v1", "<3f4"),
      ("v2", "<3f4"),
      ("attr", "<u2"),
  ])
  records = np_mod.frombuffer(
      raw, dtype=stl_dtype, offset=84, count=tri_count_hdr
  )
  v0 = records["v0"].astype(np_mod.float64)
  v1 = records["v1"].astype(np_mod.float64)
  v2 = records["v2"].astype(np_mod.float64)

  mins = np_mod.minimum(
      np_mod.minimum(v0.min(axis=0), v1.min(axis=0)), v2.min(axis=0)
  )
  maxs = np_mod.maximum(
      np_mod.maximum(v0.max(axis=0), v1.max(axis=0)), v2.max(axis=0)
  )
  x_min, y_min, z_min = float(mins[0]), float(mins[1]), float(mins[2])
  x_max, y_max, z_max = float(maxs[0]), float(maxs[1]), float(maxs[2])

  signed_vol6 = float(np_mod.einsum("ij,ij->", v0, np_mod.cross(v1, v2)))
  normals = np_mod.cross(v1 - v0, v2 - v0)
  area_sum = float(0.5 * np_mod.linalg.norm(normals, axis=1).sum())

  check_topology = tri_count_hdr <= 150000
  unique_vertex_count: int | None = None
  boundary_edges = 0
  non_manifold_edges = 0
  is_watertight: bool | None = None

  if check_topology:
    all_v = np_mod.empty((tri_count_hdr * 3, 3), dtype=np_mod.float64)
    all_v[0::3] = v0
    all_v[1::3] = v1
    all_v[2::3] = v2
    q_verts = np_mod.rint(all_v * 1e5).astype(np_mod.int64)
    q_view = q_verts.view(
        np_mod.dtype((np_mod.void, q_verts.dtype.itemsize * 3))
    ).ravel()
    uniq_v, inv = np_mod.unique(q_view, return_inverse=True)
    unique_vertex_count = int(uniq_v.size)
    tri_ids = inv.reshape(tri_count_hdr, 3)
    non_deg = (
        (tri_ids[:, 0] != tri_ids[:, 1])
        & (tri_ids[:, 1] != tri_ids[:, 2])
        & (tri_ids[:, 2] != tri_ids[:, 0])
    )
    valid_ids = tri_ids[non_deg]
    if valid_ids.size > 0:
      v_stride = unique_vertex_count + 1
      a_ids = np_mod.concatenate(
          (valid_ids[:, 0], valid_ids[:, 1], valid_ids[:, 2])
      ).astype(np_mod.int64)
      b_ids = np_mod.concatenate(
          (valid_ids[:, 1], valid_ids[:, 2], valid_ids[:, 0])
      ).astype(np_mod.int64)
      fwd_keys = a_ids * v_stride + b_ids
      uniq_fwd, counts = np_mod.unique(fwd_keys, return_counts=True)
      non_manifold_edges = int(np_mod.count_nonzero(counts != 1))
      rev_keys = (uniq_fwd % v_stride) * v_stride + (uniq_fwd // v_stride)
      idx_rev = np_mod.searchsorted(uniq_fwd, rev_keys)
      in_bounds = idx_rev < uniq_fwd.size
      matched_count = 0
      if np_mod.any(in_bounds):
        ib_idx = idx_rev[in_bounds]
        matched_count = int(
            np_mod.count_nonzero(
                (uniq_fwd[ib_idx] == rev_keys[in_bounds])
                & (counts[ib_idx] == 1)
            )
        )
      boundary_edges = int(uniq_fwd.size) - matched_count
      is_watertight = bool(
          uniq_fwd.size > 0 and boundary_edges == 0 and non_manifold_edges == 0
      )
    else:
      is_watertight = False

  triangles = list(
      zip(
          map(tuple, v0.tolist()),
          map(tuple, v1.tolist()),
          map(tuple, v2.tolist()),
      )
  )
  return triangles, _build_stl_metrology_meta(
      stl_format="binary",
      triangle_count=tri_count_hdr,
      unique_vertex_count=unique_vertex_count,
      signed_vol6=signed_vol6,
      area_sum=area_sum,
      bounds=(x_min, y_min, z_min, x_max, y_max, z_max),
      check_topology=check_topology,
      boundary_edges=boundary_edges,
      non_manifold_edges=non_manifold_edges,
      is_watertight=is_watertight,
  )


def parse_stl_triangles_and_metrology(
    stl_path: str,
) -> tuple[
    list[
        tuple[
            tuple[float, float, float],
            tuple[float, float, float],
            tuple[float, float, float],
        ]
    ],
    dict[str, Any],
]:
  """Reads a binary or ASCII `.STL` file and computes exact mesh metrology.

  Args:
    stl_path: Filesystem path to an exported `.STL` mesh.

  Returns:
    Tuple `(triangles, metrology_dict)` containing signed volume, surface area,
    bounding box, triangle count, and half-edge watertightness check.
  """
  raw = pathlib.Path(stl_path).read_bytes()
  triangles: list[
      tuple[
          tuple[float, float, float],
          tuple[float, float, float],
          tuple[float, float, float],
      ]
  ] = []

  is_binary = False
  if len(raw) >= 84:
    tri_count_hdr = struct.unpack_from("<I", raw, 80)[0]
    expected_bytes = 84 + tri_count_hdr * 50
    if expected_bytes == len(raw):
      is_binary = True
      np_mod = _try_import_numpy()
      if np_mod is not None:
        return _parse_binary_stl_metrology_numpy(raw, tri_count_hdr, np_mod)
      mv = memoryview(raw)[84:expected_bytes]
      triangles = [
          (
              (vals[3], vals[4], vals[5]),
              (vals[6], vals[7], vals[8]),
              (vals[9], vals[10], vals[11]),
          )
          for vals in struct.iter_unpack("<12fH", mv)
      ]

  if not is_binary:
    text = raw.decode("utf-8", errors="replace")
    cur_verts: list[tuple[float, float, float]] = []
    for line in text.splitlines():
      stripped = line.strip()
      if stripped.lower().startswith("vertex"):
        parts = stripped.split()
        if len(parts) >= 4:
          cur_verts.append((float(parts[1]), float(parts[2]), float(parts[3])))
          if len(cur_verts) == 3:
            triangles.append((cur_verts[0], cur_verts[1], cur_verts[2]))
            cur_verts = []

  if not triangles:
    return [], {
        "triangle_count": 0,
        "volume_mm3": 0.0,
        "surface_area_mm2": 0.0,
        "is_watertight": False,
    }

  signed_vol6 = 0.0
  area_sum = 0.0
  x_min = float("inf")
  x_max = float("-inf")
  y_min = float("inf")
  y_max = float("-inf")
  z_min = float("inf")
  z_max = float("-inf")
  check_topology = len(triangles) <= 150000
  vert_map: dict[tuple[int, int, int], int] = {}
  directed_edges: dict[tuple[int, int], int] = {}
  vert_get = vert_map.get
  edge_get = directed_edges.get
  sqrt = math.sqrt

  for v0, v1, v2 in triangles:
    v0x, v0y, v0z = v0
    v1x, v1y, v1z = v1
    v2x, v2y, v2z = v2
    if v0x < x_min:
      x_min = v0x
    if v1x < x_min:
      x_min = v1x
    if v2x < x_min:
      x_min = v2x
    if v0x > x_max:
      x_max = v0x
    if v1x > x_max:
      x_max = v1x
    if v2x > x_max:
      x_max = v2x
    if v0y < y_min:
      y_min = v0y
    if v1y < y_min:
      y_min = v1y
    if v2y < y_min:
      y_min = v2y
    if v0y > y_max:
      y_max = v0y
    if v1y > y_max:
      y_max = v1y
    if v2y > y_max:
      y_max = v2y
    if v0z < z_min:
      z_min = v0z
    if v1z < z_min:
      z_min = v1z
    if v2z < z_min:
      z_min = v2z
    if v0z > z_max:
      z_max = v0z
    if v1z > z_max:
      z_max = v1z
    if v2z > z_max:
      z_max = v2z

    # Signed tetrahedron volume contribution: v0 . (v1 x v2)
    signed_vol6 += (
        v0x * (v1y * v2z - v1z * v2y)
        + v0y * (v1z * v2x - v1x * v2z)
        + v0z * (v1x * v2y - v1y * v2x)
    )

    e1x, e1y, e1z = v1x - v0x, v1y - v0y, v1z - v0z
    e2x, e2y, e2z = v2x - v0x, v2y - v0y, v2z - v0z
    nx = e1y * e2z - e1z * e2y
    ny = e1z * e2x - e1x * e2z
    nz = e1x * e2y - e1y * e2x
    area_sum += 0.5 * sqrt(nx * nx + ny * ny + nz * nz)

    if check_topology:
      k0 = (round(v0x * 1e5), round(v0y * 1e5), round(v0z * 1e5))
      i0 = vert_get(k0)
      if i0 is None:
        i0 = len(vert_map)
        vert_map[k0] = i0
      k1 = (round(v1x * 1e5), round(v1y * 1e5), round(v1z * 1e5))
      i1 = vert_get(k1)
      if i1 is None:
        i1 = len(vert_map)
        vert_map[k1] = i1
      k2 = (round(v2x * 1e5), round(v2y * 1e5), round(v2z * 1e5))
      i2 = vert_get(k2)
      if i2 is None:
        i2 = len(vert_map)
        vert_map[k2] = i2
      if i0 != i1 and i1 != i2 and i2 != i0:
        e_01 = (i0, i1)
        directed_edges[e_01] = edge_get(e_01, 0) + 1
        e_12 = (i1, i2)
        directed_edges[e_12] = edge_get(e_12, 0) + 1
        e_20 = (i2, i0)
        directed_edges[e_20] = edge_get(e_20, 0) + 1

  boundary_edges = 0
  non_manifold_edges = 0
  if check_topology:
    for (a_id, b_id), count in directed_edges.items():
      if count != 1:
        non_manifold_edges += 1
      if edge_get((b_id, a_id), 0) != 1:
        boundary_edges += 1
    is_watertight: bool | None = bool(
        directed_edges and boundary_edges == 0 and non_manifold_edges == 0
    )
  else:
    is_watertight = None

  return triangles, _build_stl_metrology_meta(
      stl_format="binary" if is_binary else "ascii",
      triangle_count=len(triangles),
      unique_vertex_count=len(vert_map) if check_topology else None,
      signed_vol6=signed_vol6,
      area_sum=area_sum,
      bounds=(x_min, y_min, z_min, x_max, y_max, z_max),
      check_topology=check_topology,
      boundary_edges=boundary_edges,
      non_manifold_edges=non_manifold_edges,
      is_watertight=is_watertight,
  )


def verify_step_file_header(step_path: str) -> dict[str, Any]:
  """Verifies an ISO-10303-21 `.STEP` file written by OpenCASCADE or KiCad."""
  if not os.path.isfile(step_path):
    return {"valid": False, "error": f"STEP file missing: {step_path}"}
  size_bytes = os.path.getsize(step_path)
  head = pathlib.Path(step_path).read_bytes()[:512]
  has_magic = b"ISO-10303-21" in head
  return {
      "valid": bool(has_magic and size_bytes > 64),
      "size_bytes": size_bytes,
      "has_iso_10303_21_header": has_magic,
      "path": step_path,
  }


def verify_fcstd_container(fcstd_path: str) -> dict[str, Any]:
  """Verifies a native FreeCAD `.FCStd` ZIP archive containing `Document.xml`."""
  if not os.path.isfile(fcstd_path):
    return {"valid": False, "error": f"FCStd file missing: {fcstd_path}"}
  size_bytes = os.path.getsize(fcstd_path)
  try:
    with zipfile.ZipFile(fcstd_path, "r") as zf:
      names = zf.namelist()
  except zipfile.BadZipFile as err:
    return {"valid": False, "size_bytes": size_bytes, "error": str(err)}
  has_doc = "Document.xml" in names
  return {
      "valid": bool(has_doc and size_bytes > 128),
      "size_bytes": size_bytes,
      "has_document_xml": has_doc,
      "entry_count": len(names),
      "path": fcstd_path,
  }


def _point_to_triangle_dist_sq(
    p: tuple[float, float, float],
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float:
  """Returns squared Euclidean distance from 3D point `p` to triangle `(a, b, c)`."""
  abx, aby, abz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
  acx, acy, acz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
  apx, apy, apz = p[0] - a[0], p[1] - a[1], p[2] - a[2]
  d1 = abx * apx + aby * apy + abz * apz
  d2 = acx * apx + acy * apy + acz * apz
  if d1 <= 0.0 and d2 <= 0.0:
    return apx * apx + apy * apy + apz * apz

  bpx, bpy, bpz = p[0] - b[0], p[1] - b[1], p[2] - b[2]
  d3 = abx * bpx + aby * bpy + abz * bpz
  d4 = acx * bpx + acy * bpy + acz * bpz
  if d3 >= 0.0 and d4 <= d3:
    return bpx * bpx + bpy * bpy + bpz * bpz

  vc = d1 * d4 - d3 * d2
  if vc <= 0.0 and d1 >= 0.0 and d3 <= 0.0:
    v = d1 / (d1 - d3) if (d1 - d3) != 0.0 else 0.0
    dx = apx - v * abx
    dy = apy - v * aby
    dz = apz - v * abz
    return dx * dx + dy * dy + dz * dz

  cpx, cpy, cpz = p[0] - c[0], p[1] - c[1], p[2] - c[2]
  d5 = abx * cpx + aby * cpy + abz * cpz
  d6 = acx * cpx + acy * cpy + acz * cpz
  if d6 >= 0.0 and d5 <= d6:
    return cpx * cpx + cpy * cpy + cpz * cpz

  vb = d5 * d2 - d1 * d6
  if vb <= 0.0 and d2 >= 0.0 and d6 <= 0.0:
    w = d2 / (d2 - d6) if (d2 - d6) != 0.0 else 0.0
    dx = apx - w * acx
    dy = apy - w * acy
    dz = apz - w * acz
    return dx * dx + dy * dy + dz * dz

  va = d3 * d6 - d5 * d4
  if va <= 0.0 and (d4 - d3) >= 0.0 and (d5 - d6) >= 0.0:
    denom = (d4 - d3) + (d5 - d6)
    w = (d4 - d3) / denom if denom != 0.0 else 0.0
    bcx, bcy, bcz = c[0] - b[0], c[1] - b[1], c[2] - b[2]
    dx = bpx - w * bcx
    dy = bpy - w * bcy
    dz = bpz - w * bcz
    return dx * dx + dy * dy + dz * dz

  denom = va + vb + vc
  if denom == 0.0:
    return apx * apx + apy * apy + apz * apz
  v = vb / denom
  w = vc / denom
  dx = apx - abx * v - acx * w
  dy = apy - aby * v - acy * w
  dz = apz - abz * v - acz * w
  return dx * dx + dy * dy + dz * dz


def _triangle_area_mm2(
    a: tuple[float, float, float],
    b: tuple[float, float, float],
    c: tuple[float, float, float],
) -> float:
  """Returns Euclidean area (mm^2) of triangle `(a, b, c)`."""
  ux, uy, uz = b[0] - a[0], b[1] - a[1], b[2] - a[2]
  vx, vy, vz = c[0] - a[0], c[1] - a[1], c[2] - a[2]
  cx = uy * vz - uz * vy
  cy = uz * vx - ux * vz
  cz = ux * vy - uy * vx
  return 0.5 * math.sqrt(cx * cx + cy * cy + cz * cz)


_THERMAL_TIE_MAX_GAP_MM = 0.05


def build_calculix_deck_from_gmsh_inp(
    gmsh_inp_path: str,
    calculix_inp_path: str,
    *,
    study_type: str,
    youngs_modulus_mpa: float,
    poissons_ratio: float,
    density_kg_m3: float,
    fixed_bbox_face: str,
    load_bbox_face: str,
    total_force_n: float | None = None,
    delta_t_celsius: float = 0.0,
    load_dof: int = 0,
    heat_power_w: float | None = None,
    sink_temp_c: float = 25.0,
    thermal_conductivity_w_mk: float = 167.0,
    convection_h_w_m2k: float | None = None,
    ambient_temp_c: float | None = None,
    fixed_region_bbox: Sequence[float] | None = None,
    load_region_bbox: Sequence[float] | None = None,
) -> dict[str, Any]:
  """Transforms a Gmsh `.inp` mesh into a complete CalculiX `.inp` solver deck.

  Filters out 1D/2D Gmsh surface elements (`T3D2`, `CPS3`, `S6`) so CalculiX
  solves strictly 3D continuum elements (`C3D10` / `C3D4`), converts density to
  consistent `(mm, N, s, MPa, tonne/mm^3)` units (`1 kg/m^3 = 1e-12
  tonne/mm^3`) and thermal conductivity/flux to consistent `(mm, W, K)` units
  (`W/(mm*K)` with area-weighted `*DFLUX` in `W/mm^2`, optional `*FILM`
  convection in `W/(mm^2*K)`, and `DOF 11` Dirichlet sink), bridges touching
  multi-solid components (gating thermal `*EQUATION` ties on physical gap
  <= 0.05 mm), and generates boundary/load node sets.

  Args:
    gmsh_inp_path: Raw `.inp` file generated by Gmsh.
    calculix_inp_path: Output `.inp` file path to feed to `ccx -i`.
    study_type: `'static'`, `'frequency'`/`'modal'`, `'buckle'`/`'buckling'`, or
      `'thermal'`/`'heat_transfer'`.
    youngs_modulus_mpa: Elastic modulus in MPa (`N/mm^2`).
    poissons_ratio: Poisson's ratio.
    density_kg_m3: Mass density in `kg/m^3`.
    fixed_bbox_face: Bounding box face (`x_min`, `x_max`, `y_min`, `y_max`,
      `z_min`, `z_max`, or `'none'` for free-free modal).
    load_bbox_face: Bounding box face for applied force or thermal load.
    total_force_n: Total applied force in Newtons (defaults to `500.0` for
      structural studies ONLY; for thermal studies, `None` never injects a
      default power, though an explicit value is still accepted as legacy
      fallback Watts when `heat_power_w` is `None`).
    delta_t_celsius: Temperature delta in Celsius relative to `sink_temp_c`.
    load_dof: Optional explicit force DOF (`1..3`), or `0` for face normal.
    heat_power_w: Explicit total heat power in Watts (`W`) for thermal studies.
    sink_temp_c: Fixed Dirichlet sink / reference temperature in Celsius.
    thermal_conductivity_w_mk: Isotropic thermal conductivity in `W/(m*K)`.
    convection_h_w_m2k: Optional convective heat transfer coefficient `h` in
      `W/(m^2*K)` emitted as CalculiX `*FILM` on exterior non-Dirichlet faces.
    ambient_temp_c: Optional ambient sink temperature in Celsius for `*FILM`
      convection (defaults to `sink_temp_c`).

  Returns:
    Dictionary with parsed mesh node/element counts, selected BC node counts,
    boundary surface triangles for contour plotting, warnings, and consistent
    units metadata.
  """
  raw_lines = (
      pathlib.Path(gmsh_inp_path)
      .read_text(encoding="utf-8", errors="replace")
      .splitlines()
  )
  nodes: dict[int, tuple[float, float, float]] = {}
  vol_elements: dict[str, list[tuple[int, list[int]]]] = {}

  mode = ""
  cur_el_type = ""
  for raw_line in raw_lines:
    line = raw_line.strip()
    if not line or line.startswith("**"):
      continue
    upper = line.upper()
    if upper.startswith("*NODE"):
      mode = "NODE"
      continue
    if upper.startswith("*ELEMENT"):
      mode = "ELEMENT"
      type_match = re.search(r"TYPE\s*=\s*([A-Z0-9]+)", upper)
      cur_el_type = type_match.group(1) if type_match else ""
      continue
    if upper.startswith("*"):
      mode = ""
      continue

    if mode == "NODE":
      parts = [tok.strip() for tok in line.split(",") if tok.strip()]
      if len(parts) >= 4:
        nid = int(parts[0])
        nodes[nid] = (float(parts[1]), float(parts[2]), float(parts[3]))
    elif mode == "ELEMENT" and cur_el_type in SUPPORTED_CONTINUUM_ELEMENTS:
      parts = [tok.strip() for tok in line.split(",") if tok.strip()]
      if len(parts) >= 5:
        eid = int(parts[0])
        conn = [int(tok) for tok in parts[1:]]
        vol_elements.setdefault(cur_el_type, []).append((eid, conn))

  # Handle multi-line C3D10 / C3D20 element continuation lines in Gmsh .inp:
  if any(et in ("C3D10", "C3D20", "C3D20R", "C3D15") for et in vol_elements):
    vol_elements.clear()
    mode = ""
    cur_el_type = ""
    pending_eid: int | None = None
    pending_conn: list[int] = []
    expected_nodes = {
        "C3D4": 4,
        "C3D10": 10,
        "C3D8": 8,
        "C3D8R": 8,
        "C3D8I": 8,
        "C3D20": 20,
        "C3D20R": 20,
        "C3D6": 6,
        "C3D15": 15,
    }
    for raw_line in raw_lines:
      line = raw_line.strip()
      if not line or line.startswith("**"):
        continue
      upper = line.upper()
      if upper.startswith("*ELEMENT"):
        if pending_eid is not None and pending_conn:
          vol_elements.setdefault(cur_el_type, []).append(
              (pending_eid, pending_conn)
          )
          pending_eid, pending_conn = None, []
        type_match = re.search(r"TYPE\s*=\s*([A-Z0-9]+)", upper)
        cur_el_type = type_match.group(1) if type_match else ""
        mode = "ELEMENT" if cur_el_type in SUPPORTED_CONTINUUM_ELEMENTS else ""
        continue
      if upper.startswith("*"):
        if pending_eid is not None and pending_conn:
          vol_elements.setdefault(cur_el_type, []).append(
              (pending_eid, pending_conn)
          )
          pending_eid, pending_conn = None, []
        mode = ""
        continue
      if mode == "ELEMENT":
        ints = [int(tok.strip()) for tok in line.split(",") if tok.strip()]
        need = expected_nodes.get(cur_el_type, 4)
        if pending_eid is None:
          pending_eid = ints[0]
          pending_conn = ints[1:]
        else:
          pending_conn.extend(ints)
        if len(pending_conn) >= need:
          vol_elements.setdefault(cur_el_type, []).append(
              (pending_eid, pending_conn[:need])
          )
          pending_eid, pending_conn = None, []
    if pending_eid is not None and pending_conn:
      vol_elements.setdefault(cur_el_type, []).append(
          (pending_eid, pending_conn)
      )

  if not nodes or not vol_elements:
    raise RuntimeError(
        f"Gmsh mesh {gmsh_inp_path} produced {len(nodes)} nodes and 0 3D "
        "continuum volume elements."
    )

  active_node_ids: set[int] = set()
  total_el_count = 0
  for el_list in vol_elements.values():
    total_el_count += len(el_list)
    for _, conn in el_list:
      active_node_ids.update(conn)

  xs = [nodes[nid][0] for nid in active_node_ids]
  ys = [nodes[nid][1] for nid in active_node_ids]
  zs = [nodes[nid][2] for nid in active_node_ids]
  mins = (min(xs), min(ys), min(zs))
  maxs = (max(xs), max(ys), max(zs))
  spans = (
      max(1e-6, maxs[0] - mins[0]),
      max(1e-6, maxs[1] - mins[1]),
      max(1e-6, maxs[2] - mins[2]),
  )

  def _select_face_nodes(face_spec: str) -> tuple[list[int], int, float]:
    norm_spec = face_spec.strip().lower()
    if norm_spec in ("", "none"):
      return [], 2, 1.0
    if norm_spec not in BBOX_FACE_AXES:
      raise ValueError(
          f"Unsupported bbox face {face_spec!r}; expected one of "
          f"{sorted(BBOX_FACE_AXES)} or 'none'."
      )
    axis_idx, side, sign = BBOX_FACE_AXES[norm_spec]
    target_val = mins[axis_idx] if side == "min" else maxs[axis_idx]
    last_nonempty: list[int] = []
    for rel_tol in (0.015, 0.04, 0.08, 0.15):
      tol = max(1e-3, spans[axis_idx] * rel_tol)
      picked = sorted(
          nid
          for nid in active_node_ids
          if abs(nodes[nid][axis_idx] - target_val) <= tol
      )
      if len(picked) >= 3:
        return picked, axis_idx, sign
      if picked:
        last_nonempty = picked
    if last_nonempty:
      return last_nonempty, axis_idx, sign
    closest = sorted(
        active_node_ids,
        key=lambda nid: (abs(nodes[nid][axis_idx] - target_val), nid),
    )
    return sorted(closest[:3]), axis_idx, sign

  def _select_region_nodes(
      region_bbox: Sequence[Any],
  ) -> list[int]:
    flat: list[float] = []
    for item in region_bbox:
      if isinstance(item, (list, tuple)):
        flat.extend(float(v) for v in item)
      else:
        flat.append(float(item))
    if len(flat) != 6:
      raise ValueError(
          "Region bbox must contain 6 floats [min_x, min_y, min_z, max_x,"
          f" max_y, max_z]; got {len(flat)}."
      )
    rx0, ry0, rz0, rx1, ry1, rz1 = flat
    if rx0 > rx1:
      rx0, rx1 = rx1, rx0
    if ry0 > ry1:
      ry0, ry1 = ry1, ry0
    if rz0 > rz1:
      rz0, rz1 = rz1, rz0
    for tol in (0.15, 0.5, 1.5):
      picked = sorted(
          nid
          for nid in active_node_ids
          if (rx0 - tol <= nodes[nid][0] <= rx1 + tol)
          and (ry0 - tol <= nodes[nid][1] <= ry1 + tol)
          and (rz0 - tol <= nodes[nid][2] <= rz1 + tol)
      )
      if len(picked) >= 3:
        return picked
    cx, cy, cz = 0.5 * (rx0 + rx1), 0.5 * (ry0 + ry1), 0.5 * (rz0 + rz1)
    closest = sorted(
        active_node_ids,
        key=lambda nid: (
            (nodes[nid][0] - cx) ** 2
            + (nodes[nid][1] - cy) ** 2
            + (nodes[nid][2] - cz) ** 2,
            nid,
        ),
    )
    return sorted(closest[:3])

  study_norm = study_type.strip().lower()
  if fixed_region_bbox:
    fix_nodes = _select_region_nodes(fixed_region_bbox)
  else:
    fix_nodes, _, _ = _select_face_nodes(fixed_bbox_face)
  if not fix_nodes and study_norm in ("thermal", "heat_transfer"):
    fix_nodes, _, _ = _select_face_nodes("z_min")
  if load_region_bbox:
    load_nodes = _select_region_nodes(load_region_bbox)
    load_axis, load_sign = 2, -1.0
  else:
    load_nodes, load_axis, load_sign = _select_face_nodes(load_bbox_face)
  # Ensure load nodes don't collide entirely with fixed DOF nodes:
  non_fixed_load = [nid for nid in load_nodes if nid not in set(fix_nodes)]
  if non_fixed_load:
    load_nodes = non_fixed_load

  density_tonne_mm3 = density_kg_m3 * 1.0e-12
  eff_sink_temp_c = float(sink_temp_c)
  eff_k_w_mk = max(1e-6, float(thermal_conductivity_w_mk))
  k_w_per_mm_k = eff_k_w_mk * 1.0e-3
  deck_warnings: list[str] = []
  skipped_gapped_thermal_interfaces: list[dict[str, Any]] = []

  eff_force_n = 500.0 if total_force_n is None else float(total_force_n)
  is_thermal_study = study_norm in ("thermal", "heat_transfer")
  if (
      not is_thermal_study
      and "C3D4" in vol_elements
      and "C3D10" not in vol_elements
  ):
    deck_warnings.append(
        "Mesh fell back to linear C3D4 tetrahedra (order-2 C3D10"
        " meshing/Jacobian fallback); thin-walled bending parts may exhibit"
        " shear locking (over-stiff displacement / under-predicted stress)."
    )
  has_explicit_delta_t = abs(delta_t_celsius) > 1e-9
  has_explicit_flux = heat_power_w is not None or (
      total_force_n is not None and abs(float(total_force_n)) > 1e-12
  )
  if is_thermal_study:
    if (
        heat_power_w is None
        and total_force_n is None
        and not has_explicit_delta_t
    ):
      raise ValueError(
          "Thermal study requires an explicit thermal load: pass "
          "`heat_power_w` (Watts) or a non-zero `delta_t_celsius` (or an "
          "explicit legacy `total_force_n` in Watts). Refusing to silently "
          "inject the 500.0 N structural default as 500.0 W."
      )
    if heat_power_w is not None and has_explicit_delta_t:
      deck_warnings.append(
          "Conflicting thermal loads specified: both `heat_power_w` "
          f"({float(heat_power_w):.4g} W) and `delta_t_celsius` "
          f"({float(delta_t_celsius):.4g} C) were provided; applying "
          "`heat_power_w` flux and ignoring `delta_t_celsius` on Nload."
      )
    elif (
        heat_power_w is None
        and total_force_n is not None
        and abs(float(total_force_n)) > 1e-12
        and has_explicit_delta_t
    ):
      deck_warnings.append(
          "Conflicting thermal loads specified: both `total_force_n` "
          f"({float(total_force_n):.4g}) and `delta_t_celsius` "
          f"({float(delta_t_celsius):.4g} C) were provided; applying "
          "Dirichlet `delta_t_celsius` on Nload and ignoring `total_force_n`."
      )

  use_dirichlet_thermal_load = (
      is_thermal_study and heat_power_w is None and has_explicit_delta_t
  )
  eff_heat_power_w = (
      float(heat_power_w)
      if heat_power_w is not None
      else (float(total_force_n) if total_force_n is not None else 0.0)
  )
  eff_convection_h = (
      float(convection_h_w_m2k)
      if convection_h_w_m2k is not None and float(convection_h_w_m2k) > 0.0
      else 0.0
  )
  eff_ambient_temp_c = (
      float(ambient_temp_c) if ambient_temp_c is not None else eff_sink_temp_c
  )

  out: list[str] = [
      "** Generated by GemCAD Open-Source CalculiX/Gmsh Harness",
      "** Consistent units: mm, N, s, MPa, tonne/mm^3, W, K",
      "*NODE, NSET=Nall",
  ]
  for nid in sorted(active_node_ids):
    nx, ny, nz = nodes[nid]
    out.append(f"{nid}, {nx:.8e}, {ny:.8e}, {nz:.8e}")

  re_eid = 1
  # Keyed by sorted corner triplet -> (count, elem_id, face_num_1_to_4, n0, n1, n2)
  boundary_face_counts: dict[
      tuple[int, int, int], tuple[int, int, int, int, int, int]
  ] = {}
  # CalculiX C3D4/C3D10 face order: S1=(0,1,2), S2=(0,1,3), S3=(1,2,3), S4=(2,0,3)
  tet_face_idx = ((0, 2, 1), (0, 1, 3), (1, 2, 3), (2, 0, 3))
  uf_parent: dict[int, int] = {nid: nid for nid in active_node_ids}

  def _uf_find(x: int) -> int:
    root = x
    while uf_parent[root] != root:
      root = uf_parent[root]
    cur = x
    while uf_parent[cur] != root:
      nxt = uf_parent[cur]
      uf_parent[cur] = root
      cur = nxt
    return root

  for el_type, el_list in sorted(vol_elements.items()):
    out.append(f"*ELEMENT, TYPE={el_type}, ELSET=Eall")
    for _, conn in el_list:
      if conn:
        r0 = _uf_find(conn[0])
        for cn in conn[1:]:
          rc = _uf_find(cn)
          if rc != r0:
            uf_parent[rc] = r0
      if len(conn) <= 8:
        conn_str = ", ".join(str(n) for n in conn)
        out.append(f"{re_eid}, {conn_str}")
      else:
        first_row = ", ".join(str(n) for n in conn[:8])
        second_row = ", ".join(str(n) for n in conn[8:])
        out.append(f"{re_eid}, {first_row},")
        out.append(f"{second_row}")
      if el_type in ("C3D4", "C3D10") and len(conn) >= 4:
        for face_num_1, (f0, f1, f2) in enumerate(tet_face_idx, start=1):
          n0, n1, n2 = conn[f0], conn[f1], conn[f2]
          s_nodes = sorted((n0, n1, n2))
          key = (s_nodes[0], s_nodes[1], s_nodes[2])
          prev = boundary_face_counts.get(key)
          if prev is None:
            boundary_face_counts[key] = (1, re_eid, face_num_1, n0, n1, n2)
          else:
            boundary_face_counts[key] = (
                prev[0] + 1,
                prev[1],
                prev[2],
                prev[3],
                prev[4],
                prev[5],
            )
      re_eid += 1

  boundary_faces_with_el = [
      (eid, fnum, n0, n1, n2)
      for count, eid, fnum, n0, n1, n2 in boundary_face_counts.values()
      if count == 1
  ]
  boundary_tris = [(n0, n1, n2) for _, _, n0, n1, n2 in boundary_faces_with_el]
  surf_node_ids: set[int] = set()
  for n0, n1, n2 in boundary_tris:
    surf_node_ids.update((n0, n1, n2))

  comp_map: dict[int, list[int]] = {}
  for nid in sorted(active_node_ids):
    comp_map.setdefault(_uf_find(nid), []).append(nid)
  components = list(comp_map.values())

  def _comp_bbox(
      node_ids: Sequence[int],
  ) -> tuple[float, float, float, float, float, float]:
    cxs = [nodes[n][0] for n in node_ids]
    cys = [nodes[n][1] for n in node_ids]
    czs = [nodes[n][2] for n in node_ids]
    return (min(cxs), min(cys), min(czs), max(cxs), max(cys), max(czs))

  def _aabb_gap(
      b1: tuple[float, float, float, float, float, float],
      b2: tuple[float, float, float, float, float, float],
  ) -> float:
    dx = max(0.0, b1[0] - b2[3], b2[0] - b1[3])
    dy = max(0.0, b1[1] - b2[4], b2[1] - b1[4])
    dz = max(0.0, b1[2] - b2[5], b2[2] - b1[5])
    return math.sqrt(dx * dx + dy * dy + dz * dz)

  def _min_surface_gap_mm(
      comp_nodes: Sequence[int],
      comp_surf: Sequence[int],
      anch_nodes: set[int],
      anch_surf_nodes: Sequence[int],
      vertex_min_d: float,
  ) -> float:
    b_comp = _comp_bbox(comp_nodes)
    b_anch = _comp_bbox(list(anch_nodes))
    box_gap = _aabb_gap(b_comp, b_anch)
    if box_gap > _THERMAL_TIE_MAX_GAP_MM + 1e-6:
      return box_gap
    if vertex_min_d <= _THERMAL_TIE_MAX_GAP_MM + 1e-6:
      return vertex_min_d
    # For non-conformal touching faces, vertices may be offset by ~mesh_size
    # even when the physical face-to-face gap is 0.0 mm. Measure point-to-tri
    # distance against boundary triangles of the anchored set (and vice versa).
    min_d2 = vertex_min_d * vertex_min_d
    pad = _THERMAL_TIE_MAX_GAP_MM + 1e-4
    comp_set = set(comp_nodes)
    anch_tris_near = []
    comp_tris_near = []
    for n0, n1, n2 in boundary_tris:
      p0, p1, p2 = nodes[n0], nodes[n1], nodes[n2]
      tx0 = min(p0[0], p1[0], p2[0])
      ty0 = min(p0[1], p1[1], p2[1])
      tz0 = min(p0[2], p1[2], p2[2])
      tx1 = max(p0[0], p1[0], p2[0])
      ty1 = max(p0[1], p1[1], p2[1])
      tz1 = max(p0[2], p1[2], p2[2])
      if n0 in anch_nodes:
        if (
            tx1 >= b_comp[0] - pad
            and tx0 <= b_comp[3] + pad
            and ty1 >= b_comp[1] - pad
            and ty0 <= b_comp[4] + pad
            and tz1 >= b_comp[2] - pad
            and tz0 <= b_comp[5] + pad
        ):
          anch_tris_near.append((p0, p1, p2, tx0, ty0, tz0, tx1, ty1, tz1))
      elif n0 in comp_set:
        if (
            tx1 >= b_anch[0] - pad
            and tx0 <= b_anch[3] + pad
            and ty1 >= b_anch[1] - pad
            and ty0 <= b_anch[4] + pad
            and tz1 >= b_anch[2] - pad
            and tz0 <= b_anch[5] + pad
        ):
          comp_tris_near.append((p0, p1, p2, tx0, ty0, tz0, tx1, ty1, tz1))

    for u_id in comp_surf:
      pt = nodes[u_id]
      px, py, pz = pt
      for p0, p1, p2, tx0, ty0, tz0, tx1, ty1, tz1 in anch_tris_near:
        if (
            px < tx0 - pad
            or px > tx1 + pad
            or py < ty0 - pad
            or py > ty1 + pad
            or pz < tz0 - pad
            or pz > tz1 + pad
        ):
          continue
        d2 = _point_to_triangle_dist_sq(pt, p0, p1, p2)
        if d2 < min_d2:
          min_d2 = d2
          if min_d2 <= 1e-10:
            return 0.0
    for v_id in anch_surf_nodes:
      pt = nodes[v_id]
      px, py, pz = pt
      for p0, p1, p2, tx0, ty0, tz0, tx1, ty1, tz1 in comp_tris_near:
        if (
            px < tx0 - pad
            or px > tx1 + pad
            or py < ty0 - pad
            or py > ty1 + pad
            or pz < tz0 - pad
            or pz > tz1 + pad
        ):
          continue
        d2 = _point_to_triangle_dist_sq(pt, p0, p1, p2)
        if d2 < min_d2:
          min_d2 = d2
          if min_d2 <= 1e-10:
            return 0.0
    return max(box_gap, math.sqrt(max(0.0, min_d2)))

  # Bridge disconnected multi-solid assembly components across touching mates
  # so floating parts never cause singular stiffness/conductivity matrices.
  # For thermal studies, strictly gate *EQUATION ties on physical gap <= 0.05 mm
  # so real air gaps are NEVER thermally shorted (T_u = T_v).
  tied_dep_nodes: set[int] = set()
  if (
      len(components) > 1
      and fix_nodes
      and study_norm in (
          "static",
          "cte",
          "buckle",
          "buckling",
          "thermal",
          "heat_transfer",
      )
  ):
    dirichlet_nodes = set(fix_nodes)
    if use_dirichlet_thermal_load:
      dirichlet_nodes.update(load_nodes)
    anchored_all: set[int] = set()
    unanchored_comps: list[list[int]] = []
    for comp in components:
      if any(n in dirichlet_nodes for n in comp):
        anchored_all.update(comp)
      else:
        unanchored_comps.append(comp)
    if not anchored_all and components:
      anchored_all.update(components[0])
      unanchored_comps = components[1:]

    is_thermal_tie = is_thermal_study
    min_ties = 1 if is_thermal_tie else 3
    while unanchored_comps:
      anch_surf = [n for n in anchored_all if n in surf_node_ids] or sorted(
          anchored_all
      )
      if len(anch_surf) > 1500:
        anch_surf = anch_surf[:: max(1, len(anch_surf) // 1500)]
      best_comp_idx = 0
      best_d2 = float("inf")
      best_pairs_per_comp: list[list[tuple[float, int, int]]] = []
      cand_u_per_comp: list[list[int]] = []
      for c_idx, comp in enumerate(unanchored_comps):
        cand_u = [
            n
            for n in comp
            if n in surf_node_ids
            and n not in dirichlet_nodes
            and n not in tied_dep_nodes
        ]
        if len(cand_u) < min_ties:
          cand_u = [
              n
              for n in comp
              if n not in dirichlet_nodes and n not in tied_dep_nodes
          ]
        if len(cand_u) > 1200:
          cand_u = cand_u[:: max(1, len(cand_u) // 1200)]
        cand_u_per_comp.append(cand_u)
        comp_pairs: list[tuple[float, int, int]] = []
        comp_min_d2 = float("inf")
        for u_id in cand_u:
          ux, uy, uz = nodes[u_id]
          near_v = anch_surf[0]
          near_d2 = float("inf")
          for v_id in anch_surf:
            vx, vy, vz = nodes[v_id]
            d2 = (ux - vx) ** 2 + (uy - vy) ** 2 + (uz - vz) ** 2
            if d2 < near_d2:
              near_d2 = d2
              near_v = v_id
          comp_pairs.append((near_d2, u_id, near_v))
          if near_d2 < comp_min_d2:
            comp_min_d2 = near_d2
        comp_pairs.sort(key=lambda item: item[0])
        best_pairs_per_comp.append(comp_pairs)
        if comp_min_d2 < best_d2:
          best_d2 = comp_min_d2
          best_comp_idx = c_idx

      chosen_comp = unanchored_comps.pop(best_comp_idx)
      chosen_pairs = best_pairs_per_comp[best_comp_idx]
      chosen_cand_u = cand_u_per_comp[best_comp_idx]
      d_min = math.sqrt(max(0.0, best_d2))

      if is_thermal_tie:
        phys_gap_mm = _min_surface_gap_mm(
            chosen_comp, chosen_cand_u, anchored_all, anch_surf, d_min
        )
        if phys_gap_mm > _THERMAL_TIE_MAX_GAP_MM + 1e-6:
          skipped_gapped_thermal_interfaces.append({
              "component_node_count": len(chosen_comp),
              "min_gap_mm": round(phys_gap_mm, 4),
              "max_allowed_gap_mm": _THERMAL_TIE_MAX_GAP_MM,
          })
          deck_warnings.append(
              "Skipped thermal *EQUATION tie for disconnected solid "
              f"({len(chosen_comp)} nodes): physical gap "
              f"{phys_gap_mm:.4f} mm exceeds {_THERMAL_TIE_MAX_GAP_MM:.2f} mm "
              "contact threshold (air gap not thermally shorted)."
          )
          continue

      d_band = d_min + max(0.35, 0.25 * d_min)
      selected = [
          (u_id, v_id)
          for d2, u_id, v_id in chosen_pairs
          if math.sqrt(max(0.0, d2)) <= d_band
      ][:24]
      if len(selected) < min_ties:
        selected = [(u_id, v_id) for _, u_id, v_id in chosen_pairs[:min_ties]]
      for u_id, v_id in selected:
        if u_id in tied_dep_nodes or u_id in dirichlet_nodes or u_id == v_id:
          continue
        tied_dep_nodes.add(u_id)
        if is_thermal_tie:
          out.extend(["*EQUATION", "2", f"{u_id}, 11, 1.0, {v_id}, 11, -1.0"])
        else:
          for tie_dof in (1, 2, 3):
            out.extend([
                "*EQUATION",
                "2",
                f"{u_id}, {tie_dof}, 1.0, {v_id}, {tie_dof}, -1.0",
            ])
      anchored_all.update(chosen_comp)

  def _emit_nset(name: str, id_list: Sequence[int]) -> None:
    if not id_list:
      return
    out.append(f"*NSET, NSET={name}")
    for start in range(0, len(id_list), 10):
      out.append(", ".join(str(v) for v in id_list[start : start + 10]))

  _emit_nset("Nfix", fix_nodes)
  _emit_nset("Nload", load_nodes)

  out.extend([
      "*MATERIAL, NAME=MAT_ENG",
      "*ELASTIC",
      f"{youngs_modulus_mpa:.6e}, {poissons_ratio:.6f}",
      "*DENSITY",
      f"{density_tonne_mm3:.6e}",
      f"*EXPANSION, ZERO={eff_sink_temp_c:.4f}",
      "2.300000e-05",
      "*CONDUCTIVITY",
      f"{k_w_per_mm_k:.6e}",
      "*SPECIFIC HEAT",
      "8.960000e+05",
      "*SOLID SECTION, ELSET=Eall, MATERIAL=MAT_ENG",
  ])

  if study_norm in ("static", "cte") and abs(delta_t_celsius) > 1e-9:
    out.extend([
        "*INITIAL CONDITIONS, TYPE=TEMPERATURE",
        f"Nall, {eff_sink_temp_c:.6f}",
    ])
  elif is_thermal_study:
    out.extend([
        "*INITIAL CONDITIONS, TYPE=TEMPERATURE",
        f"Nall, {eff_sink_temp_c:.6f}",
    ])

  out.append("*STEP")
  dof_idx = int(load_dof) if int(load_dof) in (1, 2, 3) else (load_axis + 1)
  eff_sign = 1.0 if int(load_dof) in (1, 2, 3) else load_sign
  thermal_load_mode = ""
  dflux_face_count = 0
  dflux_area_mm2 = 0.0
  film_face_count = 0

  if study_norm in ("static", "cte"):
    out.append("*STATIC")
    if fix_nodes:
      out.extend(["*BOUNDARY", "Nfix, 1, 3, 0.0"])
    if load_nodes and abs(eff_force_n) > 1e-12:
      per_node_f = (eff_force_n * eff_sign) / float(len(load_nodes))
      out.append("*CLOAD")
      out.append(f"Nload, {dof_idx}, {per_node_f:.8e}")
    if abs(delta_t_celsius) > 1e-9:
      out.extend(
          ["*TEMPERATURE", f"Nall, {eff_sink_temp_c + delta_t_celsius:.6f}"]
      )
    out.extend([
        "*NODE FILE",
        "U",
        "*EL FILE",
        "S, E",
    ])
    if fix_nodes:
      out.extend([
          "*NODE PRINT, NSET=Nfix, TOTALS=ONLY",
          "RF",
      ])
  elif study_norm in ("frequency", "modal"):
    out.extend(["*FREQUENCY", "10"])
    if fix_nodes:
      out.extend(["*BOUNDARY", "Nfix, 1, 3, 0.0"])
    out.extend(["*NODE FILE", "U"])
  elif study_norm in ("buckle", "buckling"):
    out.extend(["*BUCKLE", "5"])
    if fix_nodes:
      out.extend(["*BOUNDARY", "Nfix, 1, 3, 0.0"])
    comp_force = abs(eff_force_n) if abs(eff_force_n) > 1e-12 else 1000.0
    if load_nodes:
      per_node_f = (-comp_force * load_sign) / float(len(load_nodes))
      out.append("*CLOAD")
      out.append(f"Nload, {dof_idx}, {per_node_f:.8e}")
    out.extend(["*NODE FILE", "U"])
  elif is_thermal_study:
    out.extend(["*HEAT TRANSFER, STEADY STATE", "1.0, 1.0"])
    if fix_nodes:
      out.extend(["*BOUNDARY", f"Nfix, 11, 11, {eff_sink_temp_c:.6f}"])
    load_node_set = set(load_nodes)
    fix_node_set = set(fix_nodes)
    if load_nodes:
      if use_dirichlet_thermal_load:
        thermal_load_mode = "dirichlet_boundary"
        out.extend([
            "*BOUNDARY",
            f"Nload, 11, 11, {eff_sink_temp_c + delta_t_celsius:.6f}",
        ])
      elif abs(eff_heat_power_w) > 1e-12:
        # Prefer area-weighted *DFLUX (W/mm^2) over uniform nodal *CFLUX to
        # avoid C3D10 corner/midside nodal weighting overshoot.
        loaded_faces = [
            (eid, fnum, _triangle_area_mm2(nodes[n0], nodes[n1], nodes[n2]))
            for eid, fnum, n0, n1, n2 in boundary_faces_with_el
            if n0 in load_node_set
            and n1 in load_node_set
            and n2 in load_node_set
        ]
        total_area = sum(area for _, _, area in loaded_faces)
        if loaded_faces and total_area > 1e-9:
          thermal_load_mode = "dflux_area_weighted"
          dflux_face_count = len(loaded_faces)
          dflux_area_mm2 = total_area
          q_w_per_mm2 = eff_heat_power_w / total_area
          out.append("*DFLUX")
          for eid, fnum, _ in loaded_faces:
            out.append(f"{eid}, S{fnum}, {q_w_per_mm2:.8e}")
        else:
          thermal_load_mode = "cflux_nodal_fallback"
          per_node_flux_w = eff_heat_power_w / float(len(load_nodes))
          out.extend(["*CFLUX", f"Nload, 11, {per_node_flux_w:.8e}"])
    if eff_convection_h > 0.0:
      # Convert h from W/(m^2*K) to consistent W/(mm^2*K) (1e-6 factor).
      h_w_per_mm2_k = eff_convection_h * 1.0e-6
      film_faces = [
          (eid, fnum)
          for eid, fnum, n0, n1, n2 in boundary_faces_with_el
          if not (
              n0 in fix_node_set and n1 in fix_node_set and n2 in fix_node_set
          )
          and not (
              use_dirichlet_thermal_load
              and n0 in load_node_set
              and n1 in load_node_set
              and n2 in load_node_set
          )
      ]
      if film_faces:
        film_face_count = len(film_faces)
        out.append("*FILM")
        for eid, fnum in film_faces:
          out.append(
              f"{eid}, F{fnum}, {eff_ambient_temp_c:.6f}, {h_w_per_mm2_k:.8e}"
          )
    out.extend(["*NODE FILE", "NT"])
  else:
    raise ValueError(
        f"Unsupported study_type {study_type!r}; expected 'static', "
        "'frequency', 'buckle', or 'thermal'."
    )

  out.append("*END STEP")
  pathlib.Path(calculix_inp_path).write_text(
      "\n".join(out) + "\n", encoding="utf-8"
  )

  reported_heat_w: float | None = None
  if is_thermal_study and not use_dirichlet_thermal_load:
    reported_heat_w = eff_heat_power_w

  return {
      "node_count": len(active_node_ids),
      "element_count": total_el_count,
      "element_types": sorted(vol_elements),
      "fixed_node_count": len(fix_nodes),
      "load_node_count": len(load_nodes),
      "connected_component_count": len(components),
      "bridged_interface_node_count": len(tied_dep_nodes),
      "skipped_gapped_thermal_interfaces": skipped_gapped_thermal_interfaces,
      "thermal_load_mode": thermal_load_mode,
      "dflux_face_count": dflux_face_count,
      "dflux_area_mm2": round(dflux_area_mm2, 6),
      "film_face_count": film_face_count,
      "convection_h_w_m2k": (
          eff_convection_h if eff_convection_h > 0.0 else None
      ),
      "ambient_temp_c": eff_ambient_temp_c if eff_convection_h > 0.0 else None,
      "warnings": deck_warnings,
      "density_tonne_mm3": density_tonne_mm3,
      "thermal_conductivity_w_per_mm_k": k_w_per_mm_k,
      "sink_temp_c": eff_sink_temp_c,
      "heat_power_w": reported_heat_w,
      "mesh_bbox_mm": {
          "x_min": round(mins[0], 6),
          "y_min": round(mins[1], 6),
          "z_min": round(mins[2], 6),
          "x_max": round(maxs[0], 6),
          "y_max": round(maxs[1], 6),
          "z_max": round(maxs[2], 6),
      },
      "nodes_map": nodes,
      "boundary_node_tris": boundary_tris,
  }


_INP_INCLUDE_INPUT_RE = re.compile(
    r"INPUT\s*=\s*\"?([^\",\r\n]+)\"?", re.IGNORECASE
)
_INP_ELEMENT_TYPE_RE = re.compile(r"TYPE\s*=\s*([A-Z0-9_]+)")
_CUSTOM_INP_EXPECTED_NODES = py_types.MappingProxyType({
    "C3D4": 4,
    "C3D10": 10,
    "C3D8": 8,
    "C3D8R": 8,
    "C3D8I": 8,
    "C3D20": 20,
    "C3D20R": 20,
    "C3D6": 6,
    "C3D15": 15,
})
_CUSTOM_INP_TET_FACES = ((0, 2, 1), (0, 1, 3), (1, 2, 3), (2, 0, 3))
_CUSTOM_INP_HEX_FACES = (
    (0, 3, 2, 1),
    (4, 5, 6, 7),
    (0, 1, 5, 4),
    (1, 2, 6, 5),
    (2, 3, 7, 6),
    (3, 0, 4, 7),
)
_CUSTOM_INP_MAX_BOUNDARY_ELEMENTS = 200_000
_CUSTOM_INP_MAX_FILE_BYTES = 8 * 1024 * 1024
_CUSTOM_INP_MAX_TOTAL_BYTES = 32 * 1024 * 1024
_CCX_ERROR_LINE_RE = re.compile(r"^\s*\*ERROR\b", re.IGNORECASE | re.MULTILINE)
_NON_STATIC_CCX_STEPS = frozenset({
    "*FREQUENCY",
    "*BUCKLE",
    "*HEAT TRANSFER",
})


def _scan_ccx_log_for_errors(
    log_path: str, *, max_tail_chars: int = 2000
) -> tuple[bool, str, str]:
  """Streams a CalculiX `.sta`/`.dat` log to detect `*ERROR` lines safely."""
  if not os.path.isfile(log_path):
    return False, "", ""
  has_error = False
  first_error_line = ""
  tail_chunks: list[str] = []
  tail_len = 0
  try:
    with open(log_path, "r", encoding="utf-8", errors="replace") as fh:
      for line in fh:
        if not has_error and _CCX_ERROR_LINE_RE.match(line):
          has_error = True
          first_error_line = line.strip()
        tail_chunks.append(line)
        tail_len += len(line)
        while tail_len > max_tail_chars * 2 and len(tail_chunks) > 1:
          tail_len -= len(tail_chunks.pop(0))
  except OSError:
    return False, "", ""
  tail = "".join(tail_chunks)[-max_tail_chars:]
  return has_error, first_error_line, tail


def _collect_custom_inp_lines(
    inp_path: str,
    *,
    max_depth: int = 4,
    root_dir: str | None = None,
    seen_paths: set[str] | None = None,
    included_files: list[str] | None = None,
    warnings_out: list[str] | None = None,
    bytes_budget: list[int] | None = None,
) -> list[str]:
  """Reads a CalculiX `.inp` file and safely expands in-tree `*INCLUDE` files."""
  canon = os.path.realpath(inp_path)
  eff_root = (
      os.path.realpath(root_dir)
      if root_dir is not None
      else os.path.dirname(canon)
  )
  visited = seen_paths if seen_paths is not None else set()
  budget = (
      bytes_budget
      if bytes_budget is not None
      else [_CUSTOM_INP_MAX_TOTAL_BYTES]
  )
  if canon in visited or not os.path.isfile(canon):
    return []
  if budget[0] <= 0:
    if warnings_out is not None:
      msg = (
          "Custom .inp summary scan reached the"
          f" {_CUSTOM_INP_MAX_TOTAL_BYTES // (1024 * 1024)} MiB total byte"
          " cap; remaining *INCLUDE files were skipped (ccx still receives"
          " the unmodified deck)."
      )
      if msg not in warnings_out:
        warnings_out.append(msg)
    return []
  visited.add(canon)
  base_dir = os.path.dirname(canon)
  lines_out: list[str] = []
  max_read = min(_CUSTOM_INP_MAX_FILE_BYTES, budget[0])
  try:
    with open(canon, "rb") as fh:
      raw_bytes = fh.read(max_read + 1)
  except OSError:
    return []
  if len(raw_bytes) > max_read:
    raw_bytes = raw_bytes[:max_read]
    if warnings_out is not None:
      warnings_out.append(
          f"Truncated summary scan of {os.path.basename(canon)!r} at"
          f" {max_read} bytes (ccx still receives the unmodified deck)."
      )
  budget[0] = max(0, budget[0] - len(raw_bytes))
  raw_lines = raw_bytes.decode("utf-8", errors="replace").splitlines()
  for raw_line in raw_lines:
    stripped = raw_line.strip()
    upper = stripped.upper()
    if upper.startswith("*INCLUDE") and max_depth > 0:
      match = _INP_INCLUDE_INPUT_RE.search(stripped)
      if match:
        inc_rel = match.group(1).strip()
        if os.path.isabs(inc_rel):
          if warnings_out is not None:
            warnings_out.append(
                f"Skipped out-of-tree *INCLUDE {inc_rel!r} during summary scan"
                " (absolute paths are not followed)."
            )
          continue
        cand_path = os.path.join(base_dir, inc_rel)
        resolved_inc = os.path.realpath(cand_path)
        try:
          in_tree = os.path.commonpath([eff_root, resolved_inc]) == eff_root
        except ValueError:
          in_tree = False
        if not in_tree:
          if warnings_out is not None:
            warnings_out.append(
                f"Skipped out-of-tree *INCLUDE {inc_rel!r} during summary scan"
                " (resolves outside deck directory)."
            )
          continue
        if os.path.isfile(resolved_inc):
          if included_files is not None:
            included_files.append(os.path.relpath(resolved_inc, eff_root))
          lines_out.extend(
              _collect_custom_inp_lines(
                  resolved_inc,
                  max_depth=max_depth - 1,
                  root_dir=eff_root,
                  seen_paths=visited,
                  included_files=included_files,
                  warnings_out=warnings_out,
                  bytes_budget=budget,
              )
          )
          continue
    lines_out.append(raw_line)
  return lines_out


def summarize_custom_calculix_inp(
    inp_path: str, *, max_include_depth: int = 4
) -> dict[str, Any]:
  """Extracts mesh counts, solver features, and surface triangles from `.inp`.

  Follows `*INCLUDE` directives safely so user-authored multi-material,
  `*CONTACT PAIR`, `*TIE`, and `*PRE-TENSION SECTION` decks report accurate
  summary telemetry and 3D contour meshes without modifying the input deck.

  Args:
    inp_path: Path to the root CalculiX `.inp` file.
    max_include_depth: Maximum `*INCLUDE` nesting depth to expand.

  Returns:
    Summary dictionary containing node/element counts, detected keywords,
    bounding box (if nodes are parsed), `nodes_map`, and `boundary_node_tris`.
  """
  included_files: list[str] = []
  summary_warnings: list[str] = []
  all_lines = _collect_custom_inp_lines(
      inp_path,
      max_depth=max_include_depth,
      included_files=included_files,
      warnings_out=summary_warnings,
  )
  nodes: dict[int, tuple[float, float, float]] = {}
  element_counts: dict[str, int] = {}
  vol_elements: dict[str, list[list[int]]] = {}
  step_keywords: list[str] = []
  has_contact = False
  has_pretension = False
  has_tie = False
  has_thermal_step = False
  material_count = 0

  mode = ""
  cur_el_type = ""
  pending_conn: list[int] = []
  in_element_record = False
  total_elements = 0

  def _flush_pending() -> None:
    nonlocal pending_conn, in_element_record, total_elements
    in_element_record = False
    if not pending_conn or not cur_el_type:
      pending_conn = []
      return
    element_counts[cur_el_type] = element_counts.get(cur_el_type, 0) + 1
    total_elements += 1
    if (
        cur_el_type in _CUSTOM_INP_EXPECTED_NODES
        and total_elements <= _CUSTOM_INP_MAX_BOUNDARY_ELEMENTS
    ):
      vol_elements.setdefault(cur_el_type, []).append(list(pending_conn))
    pending_conn = []

  for raw_line in all_lines:
    line = raw_line.strip()
    if not line or line.startswith("**"):
      continue
    upper = line.upper()
    if upper.startswith("*"):
      _flush_pending()
      kw_norm = " ".join(upper.split(",", 1)[0].split())
      if kw_norm == "*NODE":
        mode = "NODE"
        cur_el_type = ""
      elif kw_norm == "*ELEMENT":
        type_match = _INP_ELEMENT_TYPE_RE.search(upper)
        cur_el_type = type_match.group(1) if type_match else "UNKNOWN"
        mode = "ELEMENT"
      else:
        mode = ""
        cur_el_type = ""
        if kw_norm in (
            "*STATIC",
            "*FREQUENCY",
            "*BUCKLE",
            "*HEAT TRANSFER",
            "*DYNAMIC",
            "*COUPLED TEMPERATURE-DISPLACEMENT",
            "*UNCOUPLED TEMPERATURE-DISPLACEMENT",
        ):
          if kw_norm not in step_keywords:
            step_keywords.append(kw_norm)
          if "HEAT" in kw_norm or "TEMPERATURE" in kw_norm:
            has_thermal_step = True
        elif kw_norm == "*CONTACT PAIR":
          has_contact = True
        elif kw_norm == "*PRE-TENSION SECTION":
          has_pretension = True
        elif kw_norm == "*TIE":
          has_tie = True
        elif kw_norm == "*MATERIAL":
          material_count += 1
      continue

    if mode == "NODE":
      parts = [tok.strip() for tok in line.split(",") if tok.strip()]
      if len(parts) >= 4:
        try:
          nid = int(parts[0])
          nodes[nid] = (
              float(parts[1].replace("D", "E").replace("d", "e")),
              float(parts[2].replace("D", "E").replace("d", "e")),
              float(parts[3].replace("D", "E").replace("d", "e")),
          )
        except ValueError:
          pass
    elif mode == "ELEMENT":
      need = _CUSTOM_INP_EXPECTED_NODES.get(cur_el_type)
      if need is not None:
        try:
          ints = [int(tok.strip()) for tok in line.split(",") if tok.strip()]
        except ValueError:
          continue
        if not ints:
          continue
        if not in_element_record:
          in_element_record = True
          pending_conn = ints[1:]
        else:
          pending_conn.extend(ints)
        if len(pending_conn) >= need:
          pending_conn = pending_conn[:need]
          _flush_pending()
      else:
        if not line.endswith(","):
          element_counts[cur_el_type] = element_counts.get(cur_el_type, 0) + 1
          total_elements += 1
  _flush_pending()

  boundary_tris: list[tuple[int, int, int]] = []
  if total_elements <= _CUSTOM_INP_MAX_BOUNDARY_ELEMENTS and vol_elements:
    face_counts: dict[tuple[int, ...], tuple[int, tuple[int, ...]]] = {}
    for el_type, el_list in vol_elements.items():
      if el_type in ("C3D4", "C3D10"):
        for conn in el_list:
          if len(conn) < 4:
            continue
          for f0, f1, f2 in _CUSTOM_INP_TET_FACES:
            tri = (conn[f0], conn[f1], conn[f2])
            key = tuple(sorted(tri))
            prev = face_counts.get(key)
            face_counts[key] = (1, tri) if prev is None else (prev[0] + 1, tri)
      elif el_type in ("C3D8", "C3D8R", "C3D8I", "C3D20", "C3D20R"):
        for conn in el_list:
          if len(conn) < 8:
            continue
          for f0, f1, f2, f3 in _CUSTOM_INP_HEX_FACES:
            quad = (conn[f0], conn[f1], conn[f2], conn[f3])
            key = tuple(sorted(quad))
            prev = face_counts.get(key)
            face_counts[key] = (
                (1, quad) if prev is None else (prev[0] + 1, quad)
            )
    for count, face_nodes in face_counts.values():
      if count != 1:
        continue
      if len(face_nodes) == 3:
        boundary_tris.append((face_nodes[0], face_nodes[1], face_nodes[2]))
      elif len(face_nodes) == 4:
        boundary_tris.append((face_nodes[0], face_nodes[1], face_nodes[2]))
        boundary_tris.append((face_nodes[0], face_nodes[2], face_nodes[3]))

  mesh_bbox_mm: dict[str, float] = {}
  if nodes:
    xs = [pt[0] for pt in nodes.values()]
    ys = [pt[1] for pt in nodes.values()]
    zs = [pt[2] for pt in nodes.values()]
    mesh_bbox_mm = {
        "x_min": round(min(xs), 6),
        "y_min": round(min(ys), 6),
        "z_min": round(min(zs), 6),
        "x_max": round(max(xs), 6),
        "y_max": round(max(ys), 6),
        "z_max": round(max(zs), 6),
    }

  return {
      "custom_inp_mode": True,
      "node_count": len(nodes),
      "element_count": total_elements,
      "element_types": sorted(element_counts),
      "element_counts_by_type": element_counts,
      "material_count": material_count,
      "step_keywords": step_keywords,
      "has_contact": has_contact,
      "has_pretension": has_pretension,
      "has_tie": has_tie,
      "has_thermal_step": has_thermal_step,
      "included_files": included_files,
      "mesh_bbox_mm": mesh_bbox_mm,
      "warnings": summary_warnings,
      "nodes_map": nodes,
      "boundary_node_tris": boundary_tris,
  }


def _parse_frd_fixed_floats(payload: str, max_count: int = 6) -> list[float]:
  """Parses fixed-width 12-char Fortran floats (`6E12.5`) from CalculiX `.frd` rows."""
  values: list[float] = []
  for idx in range(max_count):
    chunk = payload[idx * 12 : (idx + 1) * 12].strip()
    if not chunk:
      break
    try:
      values.append(float(chunk.replace("D", "E").replace("d", "e")))
    except ValueError:
      values = [
          float(m.group(0).replace("D", "E").replace("d", "e"))
          for m in _FLOAT_TOKEN_RE.finditer(payload)
      ]
      break
  return values[:max_count]


def parse_calculix_frd_and_dat(
    frd_path: str,
    dat_path: str,
    nodes_map: Mapping[int, tuple[float, float, float]] | None = None,
    *,
    poissons_ratio: float | None = None,
) -> dict[str, Any]:
  """Parses CalculiX `.frd` nodal fields and `.dat` eigenvalue tables.

  Args:
    frd_path: Path to `<job>.frd` ASCII result file.
    dat_path: Path to `<job>.dat` tabular eigenvalue/print output file.
    nodes_map: Optional `{node_id: (x, y, z)}` coordinate map for peak
      locations.
    poissons_ratio: Optional Poisson's ratio used to scale von Mises equivalent
      strain (`1 / (sqrt(2) * (1 + nu))`); defaults to `0.33`.

  Returns:
    Dictionary with peak von Mises stress (`MPa`), peak equivalent strain,
    peak displacement (`mm`), nodal temperature range (`C`), modal frequencies
    (`Hz`), or buckling factors, plus `nodal_scalar_field` for 3D contour
    plotting.
  """
  disp_mag: dict[int, float] = {}
  disp_vectors: dict[int, tuple[float, float, float]] = {}
  disp_steps: list[dict[int, tuple[float, float, float]]] = []
  von_mises: dict[int, float] = {}
  eq_strain: dict[int, float] = {}
  temperatures: dict[int, float] = {}
  frd_coords: dict[int, tuple[float, float, float]] = dict(nodes_map or {})
  eff_nu = 0.33 if poissons_ratio is None else float(poissons_ratio)

  if os.path.isfile(frd_path):
    block = ""
    cur_disp_vec: dict[int, tuple[float, float, float]] = {}
    with open(frd_path, "r", encoding="utf-8", errors="replace") as frd_file:
      for raw_line in frd_file:
        if raw_line.startswith("    2C"):
          block = "COORD"
          continue
        if raw_line.startswith(" -4"):
          if block == "DISP" and cur_disp_vec:
            disp_steps.append(dict(cur_disp_vec))
            cur_disp_vec = {}
          header = raw_line.upper()
          if "DISP" in header:
            block = "DISP"
            disp_mag.clear()
            cur_disp_vec = {}
          elif "STRESS" in header:
            block = "STRESS"
            von_mises.clear()
          elif "TOSTRAIN" in header or "STRAIN" in header:
            block = "STRAIN"
            eq_strain.clear()
          elif "NDTEMP" in header or "TEMP" in header:
            block = "TEMP"
            temperatures.clear()
          else:
            block = ""
          continue
        if raw_line.startswith(" -3"):
          if block == "DISP" and cur_disp_vec:
            disp_steps.append(dict(cur_disp_vec))
            cur_disp_vec = {}
          block = ""
          continue
        if not block or not raw_line.startswith(" -1"):
          continue

        try:
          nid = int(raw_line[3:13].strip())
        except ValueError:
          continue
        vals = _parse_frd_fixed_floats(raw_line[13:], max_count=6)
        if block == "COORD" and len(vals) >= 3 and nid not in frd_coords:
          frd_coords[nid] = (vals[0], vals[1], vals[2])
        elif block == "DISP" and len(vals) >= 3:
          disp_mag[nid] = math.sqrt(vals[0] ** 2 + vals[1] ** 2 + vals[2] ** 2)
          cur_disp_vec[nid] = (vals[0], vals[1], vals[2])
        elif block == "STRESS" and len(vals) >= 6:
          sxx, syy, szz, sxy, syz, szx = vals[:6]
          vm_sq = 0.5 * (
              (sxx - syy) ** 2
              + (syy - szz) ** 2
              + (szz - sxx) ** 2
              + 6.0 * (sxy * sxy + syz * syz + szx * szx)
          )
          von_mises[nid] = math.sqrt(max(0.0, vm_sq))
        elif block == "STRAIN" and len(vals) >= 6:
          exx, eyy, ezz, exy, eyz, ezx = vals[:6]
          denom = math.sqrt(2.0) * max(1e-6, 1.0 + eff_nu)
          dev_sq = (
              (exx - eyy) ** 2
              + (eyy - ezz) ** 2
              + (ezz - exx) ** 2
              + 6.0 * (exy * exy + eyz * eyz + ezx * ezx)
          )
          eq_strain[nid] = math.sqrt(max(0.0, dev_sq)) / denom
        elif block == "TEMP" and vals:
          temperatures[nid] = vals[0]
      if block == "DISP" and cur_disp_vec:
        disp_steps.append(dict(cur_disp_vec))

  modal_frequencies_hz: list[float] = []
  buckling_factors: list[float] = []
  if os.path.isfile(dat_path):
    dat_text = pathlib.Path(dat_path).read_text(
        encoding="utf-8", errors="replace"
    )
    in_eig = False
    in_buckle = False
    for raw_line in dat_text.splitlines():
      stripped = raw_line.strip()
      upper = stripped.upper()
      upper_nospace = upper.replace(" ", "")
      if "EIGENVALUEOUTPUT" in upper_nospace or (
          "EIGENVALUE" in upper and "FREQUENCY" in upper
      ):
        in_eig = True
        in_buckle = False
        continue
      if "BUCKLINGFACTOROUTPUT" in upper_nospace or (
          "BUCKLING" in upper
          and ("FACTOR" in upper or "MODENO" in upper_nospace)
      ):
        in_buckle = True
        in_eig = False
        continue
      if not stripped or upper_nospace in ("FACTOR", "BUCKLINGFACTOR"):
        continue
      tokens = stripped.split()
      if in_eig:
        if len(tokens) >= 4 and tokens[0].isdigit():
          try:
            # CalculiX .dat columns: MODE, EIGENVALUE, REAL_RAD_S, REAL_CYCLES_HZ, IMAG
            modal_frequencies_hz.append(float(tokens[3].replace("D", "E")))
          except ValueError:
            in_eig = False
        elif modal_frequencies_hz and not tokens[0].startswith("("):
          in_eig = False
      elif in_buckle:
        if len(tokens) >= 2 and tokens[0].isdigit():
          try:
            buckling_factors.append(float(tokens[1].replace("D", "E")))
          except ValueError:
            in_buckle = False
        elif buckling_factors and not tokens[0].startswith("("):
          in_buckle = False

  if disp_steps:
    if buckling_factors and len(disp_steps) >= 2:
      # In *BUCKLE, step 0 is pre-buckling static disp; step 1 is Buckling Mode 1
      disp_vectors = disp_steps[1]
    elif modal_frequencies_hz:
      # In *FREQUENCY, step 0 is the fundamental eigenmode (Mode 1).
      disp_vectors = disp_steps[0]
    else:
      # In multi-step static/nonlinear decks (e.g., bolt preload followed by
      # operational load), match final-step stress, strain, and temperature.
      disp_vectors = disp_steps[-1]
    disp_mag = {
        nid: math.sqrt(v[0] ** 2 + v[1] ** 2 + v[2] ** 2)
        for nid, v in disp_vectors.items()
    }

  summary: dict[str, Any] = {}
  contour_field: dict[int, float] = {}
  if von_mises:
    max_vm_nid = max(von_mises, key=lambda k: von_mises[k])
    summary["max_von_mises_mpa"] = round(von_mises[max_vm_nid], 6)
    summary["min_von_mises_mpa"] = round(min(von_mises.values()), 6)
    summary["max_stress_node_id"] = max_vm_nid
    if max_vm_nid in frd_coords:
      summary["max_stress_xyz_mm"] = [
          round(c, 4) for c in frd_coords[max_vm_nid]
      ]
    contour_field = von_mises

  if eq_strain:
    max_eq_nid = max(eq_strain, key=lambda k: eq_strain[k])
    max_eq_val = eq_strain[max_eq_nid]
    summary["max_equivalent_strain"] = round(max_eq_val, 8)
    summary["max_equivalent_strain_microstrain"] = round(max_eq_val * 1.0e6, 2)
    summary["max_strain_node_id"] = max_eq_nid
    if max_eq_nid in frd_coords:
      summary["max_strain_xyz_mm"] = [
          round(c, 4) for c in frd_coords[max_eq_nid]
      ]

  if disp_mag:
    max_u_nid = max(disp_mag, key=lambda k: disp_mag[k])
    summary["max_displacement_mm"] = round(disp_mag[max_u_nid], 8)
    summary["max_displacement_node_id"] = max_u_nid
    if max_u_nid in frd_coords:
      summary["max_displacement_xyz_mm"] = [
          round(c, 4) for c in frd_coords[max_u_nid]
      ]
    if not contour_field:
      contour_field = disp_mag

  if temperatures:
    max_t_nid = max(temperatures, key=lambda k: temperatures[k])
    min_t_nid = min(temperatures, key=lambda k: temperatures[k])
    summary["max_temperature_c"] = round(temperatures[max_t_nid], 6)
    summary["min_temperature_c"] = round(temperatures[min_t_nid], 6)
    summary["max_temp_node_id"] = max_t_nid
    if not contour_field:
      contour_field = temperatures

  if modal_frequencies_hz:
    summary["modal_frequencies_hz"] = [
        round(f, 4) for f in modal_frequencies_hz
    ]
    summary["fundamental_frequency_hz"] = round(modal_frequencies_hz[0], 4)

  if buckling_factors:
    summary["buckling_load_factors"] = [round(b, 6) for b in buckling_factors]
    summary["critical_buckling_factor"] = round(buckling_factors[0], 6)

  summary["nodal_scalar_field"] = contour_field
  summary["nodal_von_mises"] = von_mises
  summary["nodal_disp_mag"] = disp_mag
  summary["nodal_disp_vectors"] = disp_vectors
  summary["disp_steps"] = disp_steps
  summary["nodal_temperatures"] = temperatures
  summary["frd_coords"] = frd_coords
  return summary


def parse_ngspice_ascii_raw_and_log(
    raw_path: str,
    log_path: str,
) -> dict[str, Any]:
  """Parses an Ngspice ASCII `.raw` waveform file (`SPICE_ASCIIRAWFILE=1`) and `.log`.

  Args:
    raw_path: Path to the ASCII SPICE rawfile written by `ngspice -b -r`.
    log_path: Path to the Ngspice stdout/measurement log written by `-o`.

  Returns:
    Structured dictionary with `plots`, per-variable waveform statistics,
    and `.meas` scalar measurements.
  """
  plots: list[dict[str, Any]] = []
  if os.path.isfile(raw_path):
    lines = (
        pathlib.Path(raw_path)
        .read_text(encoding="utf-8", errors="replace")
        .splitlines()
    )
    idx = 0
    total_lines = len(lines)
    while idx < total_lines:
      title = ""
      plotname = ""
      flags_str = "real"
      n_vars = 0
      n_pts = 0
      variables: list[dict[str, str]] = []

      while idx < total_lines:
        line = lines[idx]
        low = line.lower()
        if low.startswith("title:"):
          title = line.split(":", 1)[1].strip()
        elif low.startswith("plotname:"):
          plotname = line.split(":", 1)[1].strip()
        elif low.startswith("flags:"):
          flags_str = line.split(":", 1)[1].strip().lower()
        elif low.startswith("no. variables:"):
          n_vars = int(line.split(":", 1)[1].strip())
        elif low.startswith("no. points:"):
          n_pts = int(line.split(":", 1)[1].strip())
        elif low.startswith("variables:"):
          idx += 1
          for _ in range(n_vars):
            if idx < total_lines:
              vparts = lines[idx].strip().split()
              if len(vparts) >= 3:
                variables.append({
                    "index": vparts[0],
                    "name": vparts[1],
                    "unit_type": vparts[2],
                })
              idx += 1
          continue
        elif low.startswith("values:"):
          idx += 1
          break
        idx += 1

      if n_vars > 0 and n_pts > 0 and variables:
        is_complex = "complex" in flags_str
        series: list[list[float]] = [[] for _ in range(n_vars)]
        phases_deg: list[list[float]] = [[] for _ in range(n_vars)]
        for _ in range(n_pts):
          for v_idx in range(n_vars):
            while idx < total_lines and not lines[idx].strip():
              idx += 1
            if idx >= total_lines:
              break
            row_tokens = lines[idx].strip().split()
            val_token = row_tokens[-1]
            idx += 1
            if is_complex and "," in val_token:
              re_s, im_s = val_token.split(",", 1)
              re_v, im_v = float(re_s), float(im_s)
              series[v_idx].append(math.hypot(re_v, im_v))
              phases_deg[v_idx].append(math.degrees(math.atan2(im_v, re_v)))
            else:
              series[v_idx].append(float(val_token.split(",")[0]))

        signals_summary: dict[str, Any] = {}
        downsample_step = max(1, n_pts // 128)
        for v_idx, var_meta in enumerate(variables):
          vals = series[v_idx]
          if not vals:
            continue
          v_name = var_meta["name"]
          mean_v = sum(vals) / len(vals)
          rms_v = math.sqrt(sum(x * x for x in vals) / len(vals))
          sig_entry: dict[str, Any] = {
              "unit_type": var_meta["unit_type"],
              "min": round(min(vals), 8),
              "max": round(max(vals), 8),
              "mean": round(mean_v, 8),
              "rms": round(rms_v, 8),
              "initial": round(vals[0], 8),
              "final": round(vals[-1], 8),
              "peak_to_peak": round(max(vals) - min(vals), 8),
              "samples": [round(x, 8) for x in vals[::downsample_step]],
          }
          if is_complex and phases_deg[v_idx]:
            sig_entry["phase_deg_samples"] = [
                round(p, 4) for p in phases_deg[v_idx][::downsample_step]
            ]
          signals_summary[v_name] = sig_entry

        plots.append({
            "title": title,
            "plotname": plotname,
            "flags": flags_str,
            "num_points": n_pts,
            "num_variables": n_vars,
            "signals": signals_summary,
        })

  measurements: dict[str, float] = {}
  log_excerpt = ""
  if os.path.isfile(log_path):
    log_text = pathlib.Path(log_path).read_text(
        encoding="utf-8", errors="replace"
    )
    log_excerpt = log_text[-2000:].strip()
    meas_re = re.compile(
        r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)"
    )
    for line in log_text.splitlines():
      match = meas_re.match(line)
      if match:
        m_name = match.group(1)
        if (
            m_name.lower() not in ("temp", "tnom", "time", "step", "stack")
            and "bytes" not in line.lower()
            and "mb." not in line.lower()
        ):
          measurements[m_name] = float(match.group(2))

  return {
      "plot_count": len(plots),
      "plots": plots,
      "measurements": measurements,
      "log_excerpt": log_excerpt,
  }


def render_ngspice_waveforms_png(
    plots: Sequence[Mapping[str, Any]],
    output_png_path: str,
) -> str:
  """Renders a clean multi-trace SPICE waveform PNG when sweep points >= 2."""
  if not plots:
    return ""
  active_plot = next(
      (p for p in plots if int(p.get("num_points", 0)) >= 2),
      None,
  )
  if active_plot is None:
    return ""
  signals = active_plot.get("signals")
  if not isinstance(signals, Mapping) or len(signals) < 2:
    return ""

  sig_items = list(signals.items())
  x_samples = list(sig_items[0][1].get("samples") or [])
  if len(x_samples) < 2:
    return ""

  width, height = 840, 480
  rgb = bytearray([250, 251, 253] * (width * height))
  pad_l, pad_r, pad_t, pad_b = 60, 30, 30, 45
  pw = width - pad_l - pad_r
  ph = height - pad_t - pad_b

  # Grid lines & axes
  for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
    gy = pad_t + int(ph * frac)
    gx = pad_l + int(pw * frac)
    _draw_line_rgb(
        rgb, width, height, pad_l, gy, pad_l + pw, gy, (224, 228, 235)
    )
    _draw_line_rgb(
        rgb, width, height, gx, pad_t, gx, pad_t + ph, (224, 228, 235)
    )
  _draw_line_rgb(
      rgb, width, height, pad_l, pad_t, pad_l, pad_t + ph, (90, 100, 115)
  )
  _draw_line_rgb(
      rgb,
      width,
      height,
      pad_l,
      pad_t + ph,
      pad_l + pw,
      pad_t + ph,
      (90, 100, 115),
  )

  y_traces = [
      (name, list(meta.get("samples") or []))
      for name, meta in sig_items[1:7]
      if len(meta.get("samples") or []) == len(x_samples)
  ]
  if not y_traces:
    return ""

  all_y = [val for _, ys in y_traces for val in ys]
  x_min, x_max = min(x_samples), max(x_samples)
  y_min, y_max = min(all_y), max(all_y)
  x_span = max(1e-18, x_max - x_min)
  y_span = max(1e-18, y_max - y_min)

  palette = (
      (31, 119, 180),
      (214, 39, 40),
      (44, 160, 44),
      (255, 127, 14),
      (148, 103, 189),
      (23, 190, 207),
  )
  for t_idx, (_, ys) in enumerate(y_traces):
    col = palette[t_idx % len(palette)]
    for i in range(len(x_samples) - 1):
      px0 = pad_l + int(((x_samples[i] - x_min) / x_span) * pw)
      py0 = pad_t + ph - int(((ys[i] - y_min) / y_span) * ph)
      px1 = pad_l + int(((x_samples[i + 1] - x_min) / x_span) * pw)
      py1 = pad_t + ph - int(((ys[i + 1] - y_min) / y_span) * ph)
      _draw_line_rgb(rgb, width, height, px0, py0, px1, py1, col)
      _draw_line_rgb(rgb, width, height, px0, py0 + 1, px1, py1 + 1, col)

  pathlib.Path(output_png_path).write_bytes(_encode_rgb_png(width, height, rgb))
  return output_png_path


# Hard cap on a declared press-fit's estimated radial penetration. Real ISO
# interference fits stay well under this; anything deeper is a part crash.
PRESS_FIT_MAX_PENETRATION_CAP_MM = 0.2
PRESS_FIT_DEFAULT_MAX_PENETRATION_MM = 0.05


def parse_declared_interferences(raw_json: str) -> list[dict[str, Any]]:
  """Parses and validates the `declared_interferences_json` tool argument.

  Args:
    raw_json: JSON list. Each item is either a `[a, b]` solid-index pair or an
      object `{"solids": [a, b], "max_penetration_mm": 0.05, "max_volume_mm3":
      30.0, "note": "H7/p6 stator press-fit"}`.

  Returns:
    Normalized list of `{"solids": [a, b], "max_penetration_mm", ...}` dicts.

  Raises:
    ValueError: If the JSON is malformed or a bound is out of range.
  """
  if not str(raw_json or "").strip():
    return []
  items = json.loads(raw_json)
  if not isinstance(items, list):
    raise ValueError("declared_interferences_json must be a JSON list.")
  out: list[dict[str, Any]] = []
  for item in items:
    spec: Any = {"solids": item} if isinstance(item, list) else item
    if not isinstance(spec, dict):
      raise ValueError(f"Invalid declared interference entry: {item!r}")
    pair = spec.get("solids")
    if (
        not isinstance(pair, list)
        or len(pair) != 2
        or not all(
            isinstance(v, int) and not isinstance(v, bool) and v >= 0
            for v in pair
        )
        or pair[0] == pair[1]
    ):
      raise ValueError(
          "Each declared interference needs `solids: [a, b]` with two distinct"
          f" non-negative solid indices; got {pair!r}."
      )
    max_pen = spec.get(
        "max_penetration_mm", PRESS_FIT_DEFAULT_MAX_PENETRATION_MM
    )
    max_vol = spec.get("max_volume_mm3")
    is_num = lambda v: (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and math.isfinite(v)
    )
    if not is_num(max_pen) or (
        max_vol is not None and not (is_num(max_vol) and max_vol > 0.0)
    ):
      raise ValueError(
          "max_penetration_mm and max_volume_mm3 must be finite numbers"
          f" (max_volume_mm3 > 0); got {max_pen!r}, {max_vol!r}."
      )
    if not 0.0 < max_pen <= PRESS_FIT_MAX_PENETRATION_CAP_MM:
      raise ValueError(
          "max_penetration_mm must be in"
          f" (0, {PRESS_FIT_MAX_PENETRATION_CAP_MM}] mm for a press-fit; got"
          f" {max_pen}."
      )
    out.append({
        "solids": sorted(pair),
        "max_penetration_mm": float(max_pen),
        "max_volume_mm3": None if max_vol is None else float(max_vol),
        "note": str(spec.get("note", ""))[:200],
    })
  return out


# Source for the multi-solid interference + mating-contact audit. It is exec'd
# inside the CadQuery/Build123d driver subprocess (where `OCP` is importable),
# and `_summarize_contact_graph` is pure Python so it is unit-testable anywhere.
def _load_assembly_contact_audit_src() -> str:
  """Loads the standalone multi-solid contact audit runtime script."""
  raw_dir = pathlib.Path(__file__).parent
  res_dir = pathlib.Path(__file__).resolve().parent
  candidates = (
      raw_dir / "runtime_scripts" / "assembly_contact_audit.py",
      res_dir / "runtime_scripts" / "assembly_contact_audit.py",
      raw_dir
      / "tool_harness"
      / "runtime_scripts"
      / "assembly_contact_audit.py",
      res_dir
      / "tool_harness"
      / "runtime_scripts"
      / "assembly_contact_audit.py",
      raw_dir.parent
      / "tool_harness"
      / "runtime_scripts"
      / "assembly_contact_audit.py",
      res_dir.parent
      / "tool_harness"
      / "runtime_scripts"
      / "assembly_contact_audit.py",
  )
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  searched = ", ".join(str(c) for c in candidates)
  raise FileNotFoundError(
      f"Could not locate assembly_contact_audit.py; searched: {searched}"
  )


ASSEMBLY_CONTACT_AUDIT_SRC = _load_assembly_contact_audit_src()

DEFAULT_OCP_WARM_WORKER_MAX_JOBS = 50
DEFAULT_OCP_WARM_WORKER_IDLE_TTL_S = 300.0
DEFAULT_OCP_WARM_WORKER_READY_TIMEOUT_S = 60.0
_LIVE_OCP_WARM_POOLS: weakref.WeakSet[_OcpWarmWorkerPool] = weakref.WeakSet()
_OCP_WARM_POOLS_LOCK = threading.Lock()


def _resolve_runtime_script_path(filename: str) -> str:
  """Locates a standalone script under `tool_harness/runtime_scripts/`."""
  raw_dir = pathlib.Path(__file__).parent
  res_dir = pathlib.Path(__file__).resolve().parent
  candidates = (
      raw_dir / "runtime_scripts" / filename,
      res_dir / "runtime_scripts" / filename,
      raw_dir / "tool_harness" / "runtime_scripts" / filename,
      res_dir / "tool_harness" / "runtime_scripts" / filename,
      raw_dir.parent / "tool_harness" / "runtime_scripts" / filename,
      res_dir.parent / "tool_harness" / "runtime_scripts" / filename,
  )
  for cand in candidates:
    try:
      if cand.is_file():
        return str(cand)
    except OSError:
      continue
  return ""


def _resolve_ocp_warm_worker_path() -> str:
  """Locates the standalone `ocp_warm_worker.py` runtime helper script."""
  return _resolve_runtime_script_path("ocp_warm_worker.py")


def _resolve_runtime_introspect_path() -> str:
  """Locates the standalone `runtime_introspect.py` runtime helper script."""
  return _resolve_runtime_script_path("runtime_introspect.py")


def _is_ocp_warm_worker_enabled() -> bool:
  """Returns False when disabled via `GEMCAD_OCP_WARM_WORKER=0`."""
  raw = os.environ.get("GEMCAD_OCP_WARM_WORKER", "1").strip().lower()
  return raw not in ("0", "false", "off", "no", "disabled")


_OCP_WARM_CAPTURE_MAX_BYTES = 262144
_OCP_WARM_CTRL_MAX_LINE_CHARS = 65536
_OCP_WARM_STDERR_MAX_LINE_CHARS = 1024
_OCP_WARM_REPLY_QUEUE_MAXSIZE = 32
_SIGBUS_NUM = int(getattr(signal, "SIGBUS", 7))
_NATIVE_CRASH_RETURN_CODES: frozenset[int] = frozenset({
    3221225477,  # Windows STATUS_ACCESS_VIOLATION (0xC0000005 unsigned)
    -1073741819,  # Windows STATUS_ACCESS_VIOLATION (0xC0000005 signed)
    -11,  # POSIX SIGSEGV
    139,  # POSIX 128 + SIGSEGV
    -6,  # POSIX SIGABRT
    134,  # POSIX 128 + SIGABRT
    -_SIGBUS_NUM,  # POSIX SIGBUS (7 on Linux, 10 on macOS)
    128 + _SIGBUS_NUM,  # POSIX 128 + SIGBUS
})


def _is_native_crash_returncode(returncode: int | None) -> bool:
  """Returns True when `returncode` indicates a native C/C++ signal or AV crash."""
  return returncode is not None and returncode in _NATIVE_CRASH_RETURN_CODES


def _describe_native_crash_returncode(returncode: int) -> str:
  """Returns a concise human-readable label for a native crash exit code."""
  if returncode in (3221225477, -1073741819):
    return f"0xC0000005 / Windows access violation (exit_code={returncode})"
  if returncode in (-11, 139):
    return f"SIGSEGV / segmentation fault (exit_code={returncode})"
  if returncode in (-6, 134):
    return f"SIGABRT / abort (exit_code={returncode})"
  if returncode in (-_SIGBUS_NUM, 128 + _SIGBUS_NUM):
    return f"SIGBUS / bus error (exit_code={returncode})"
  return f"native signal/exception (exit_code={returncode})"


def _format_native_cad_kernel_crash_message(
    engine: str, returncode: int
) -> str:
  """Builds an OCCT/CAD kernel crash diagnostic for native process exits."""
  crash_label = _describe_native_crash_returncode(returncode)
  return (
      f"Native OCCT/CAD kernel crash in {engine}: {crash_label}. "
      "This is a native OpenCASCADE access violation/crash rather than a"
      " transient worker issue, typically triggered by a geometry operation"
      " (boolean union/cut, fillet, chamfer, loft, sweep, or shell/offset)."
      " Simplify or bisect the geometry instead of retrying the same script"
      " unchanged."
  )


def _read_bounded_line(pipe: Any, max_chars: int) -> tuple[str, bool]:
  """Reads one text line capped at `max_chars`; drains oversized remainders."""
  chunk = pipe.readline(max_chars + 1)
  if not chunk:
    return "", False
  if chunk.endswith("\n") or len(chunk) <= max_chars:
    return chunk, False
  while True:
    discard = pipe.readline(65536)
    if not discard or discard.endswith("\n"):
      break
  return chunk[:max_chars], True


def _resolve_executable_python(py_bin: str) -> str:
  """Resolves `py_bin` safely without matching CWD or Windows Store stubs."""
  raw = str(py_bin or "").strip()
  if not raw:
    return ""
  if os.path.dirname(raw):
    if _is_windows_apps_stub(raw) or not os.path.isfile(raw):
      return ""
    if os.name != "nt" and not os.access(raw, os.X_OK):
      return ""
    return os.path.abspath(raw)
  raw_path = os.environ.get("PATH", "")
  filtered_dirs: list[str] = []
  for raw_entry in raw_path.split(os.pathsep):
    entry = raw_entry.strip().strip('"')
    if entry and os.path.isabs(entry) and not _is_windows_apps_path(entry):
      filtered_dirs.append(entry)
  if not filtered_dirs:
    return ""
  allowed_dirs = {
      os.path.normcase(os.path.realpath(entry)) for entry in filtered_dirs
  }
  found = (
      safe_which(
          raw, path=os.pathsep.join(filtered_dirs), skip_windows_apps=True
      )
      or ""
  )
  if not found or not os.path.isfile(found) or _is_windows_apps_stub(found):
    return ""
  abs_found = os.path.abspath(found)
  found_dir = os.path.normcase(os.path.realpath(os.path.dirname(abs_found)))
  if found_dir not in allowed_dirs:
    return ""
  return abs_found


def _read_text_best_effort(
    path: str, max_bytes: int = _OCP_WARM_CAPTURE_MAX_BYTES
) -> str:
  """Reads a bounded UTF-8 tail from an owner-only regular capture file."""
  if not path:
    return ""
  try:
    lst = os.lstat(path)
  except OSError:
    return ""
  if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
    return ""
  if os.name == "nt":
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    if getattr(lst, "st_file_attributes", 0) & reparse_flag:
      return ""
  flags = (
      os.O_RDONLY
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_NONBLOCK", 0)
      | getattr(os, "O_BINARY", 0)
  )
  fd = -1
  try:
    fd = os.open(path, flags)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      return ""
    if os.name != "nt":
      if st.st_ino != lst.st_ino or st.st_dev != lst.st_dev:
        return ""
      if hasattr(os, "geteuid") and st.st_uid != os.geteuid():
        return ""
      if (st.st_mode & 0o077) != 0:
        return ""
    elif lst.st_ino or st.st_ino:
      if st.st_ino != lst.st_ino or st.st_dev != lst.st_dev:
        return ""
    cap = max(1, int(max_bytes))
    if st.st_size > cap:
      os.lseek(fd, st.st_size - cap, os.SEEK_SET)
    chunks: list[bytes] = []
    remaining = cap
    while remaining > 0:
      block = os.read(fd, min(65536, remaining))
      if not block:
        break
      chunks.append(block)
      remaining -= len(block)
    return b"".join(chunks).decode("utf-8", errors="replace")
  except OSError:
    return ""
  finally:
    if fd >= 0:
      try:
        os.close(fd)
      except OSError:
        pass


class _WinJobBasicLimitInfo(ctypes.Structure):
  """Win32 `JOBOBJECT_BASIC_LIMIT_INFORMATION` layout for Kill-On-Close."""

  _fields_ = [
      ("PerProcessUserTimeLimit", ctypes.c_int64),
      ("PerJobUserTimeLimit", ctypes.c_int64),
      ("LimitFlags", ctypes.c_uint32),
      ("MinimumWorkingSetSize", ctypes.c_size_t),
      ("MaximumWorkingSetSize", ctypes.c_size_t),
      ("ActiveProcessLimit", ctypes.c_uint32),
      ("Affinity", ctypes.c_size_t),
      ("PriorityClass", ctypes.c_uint32),
      ("SchedulingClass", ctypes.c_uint32),
  ]


class _WinJobIoCounters(ctypes.Structure):
  """Win32 `IO_COUNTERS` layout embedded in extended job limit info."""

  _fields_ = [
      ("ReadOperationCount", ctypes.c_uint64),
      ("WriteOperationCount", ctypes.c_uint64),
      ("OtherOperationCount", ctypes.c_uint64),
      ("ReadTransferCount", ctypes.c_uint64),
      ("WriteTransferCount", ctypes.c_uint64),
      ("OtherTransferCount", ctypes.c_uint64),
  ]


class _WinJobExtendedLimitInfo(ctypes.Structure):
  """Win32 `JOBOBJECT_EXTENDED_LIMIT_INFORMATION` layout."""

  _fields_ = [
      ("BasicLimitInformation", _WinJobBasicLimitInfo),
      ("IoInfo", _WinJobIoCounters),
      ("ProcessMemoryLimit", ctypes.c_size_t),
      ("JobMemoryLimit", ctypes.c_size_t),
      ("PeakProcessMemoryUsed", ctypes.c_size_t),
      ("PeakJobMemoryUsed", ctypes.c_size_t),
  ]


class _WinJobBasicAccountingInfo(ctypes.Structure):
  """Win32 `JOBOBJECT_BASIC_ACCOUNTING_INFORMATION` layout."""

  _fields_ = [
      ("TotalUserTime", ctypes.c_int64),
      ("TotalKernelTime", ctypes.c_int64),
      ("ThisPeriodTotalUserTime", ctypes.c_int64),
      ("ThisPeriodTotalKernelTime", ctypes.c_int64),
      ("TotalPageFaultCount", ctypes.c_uint32),
      ("TotalProcesses", ctypes.c_uint32),
      ("ActiveProcesses", ctypes.c_uint32),
      ("TotalTerminatedProcesses", ctypes.c_uint32),
  ]


_WIN_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_WIN_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION = 1
_WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


def _get_win32_kernel32() -> Any | None:
  """Returns configured `kernel32` DLL on Windows, or `None` elsewhere."""
  if os.name != "nt":
    return None
  windll: Any = getattr(ctypes, "windll", None)
  k32: Any = getattr(windll, "kernel32", None)
  if k32 is None:
    return None
  try:
    k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    k32.CreateJobObjectW.restype = ctypes.c_void_p
    k32.SetInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    k32.SetInformationJobObject.restype = ctypes.c_int
    k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    k32.AssignProcessToJobObject.restype = ctypes.c_int
    k32.QueryInformationJobObject.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    k32.QueryInformationJobObject.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32
  except Exception:  # pylint: disable=broad-exception-caught
    return None


def _close_windows_job_handle(job_handle: int | None) -> None:
  """Closes a Win32 Job Object handle, triggering Kill-On-Close reaping."""
  if not job_handle:
    return
  k32 = _get_win32_kernel32()
  if k32 is None:
    return
  try:
    k32.CloseHandle(ctypes.c_void_p(job_handle))
  except Exception:  # pylint: disable=broad-exception-caught
    pass


def _attach_windows_kill_on_close_job(
    proc: subprocess.Popen[Any],
) -> int | None:
  """Assigns a Windows child process to a `KILL_ON_JOB_CLOSE` Job Object."""
  k32 = _get_win32_kernel32()
  if k32 is None:
    return None
  proc_handle = getattr(proc, "_handle", None)
  if not proc_handle:
    return None
  job = 0
  try:
    job = int(k32.CreateJobObjectW(None, None) or 0)
    if not job:
      return None
    info = _WinJobExtendedLimitInfo()
    info.BasicLimitInformation.LimitFlags = (
        _WIN_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    )
    ok_set = k32.SetInformationJobObject(
        ctypes.c_void_p(job),
        _WIN_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    )
    if not ok_set:
      _close_windows_job_handle(job)
      return None
    ok_assign = k32.AssignProcessToJobObject(
        ctypes.c_void_p(job), ctypes.c_void_p(int(proc_handle))
    )
    if not ok_assign:
      _close_windows_job_handle(job)
      return None
    return job
  except Exception:  # pylint: disable=broad-exception-caught
    if job:
      _close_windows_job_handle(job)
    return None


def _query_windows_job_active_processes(job_handle: int | None) -> int:
  """Returns active process count inside a Win32 Job Object (0 if unavailable)."""
  if not job_handle:
    return 0
  k32 = _get_win32_kernel32()
  if k32 is None:
    return 0
  try:
    acct = _WinJobBasicAccountingInfo()
    ok = k32.QueryInformationJobObject(
        ctypes.c_void_p(job_handle),
        _WIN_JOB_OBJECT_BASIC_ACCOUNTING_INFORMATION,
        ctypes.byref(acct),
        ctypes.sizeof(acct),
        None,
    )
    return int(acct.ActiveProcesses) if ok else 0
  except Exception:  # pylint: disable=broad-exception-caught
    return 0


class _OcpWarmWorkerHandle:
  """Manages one persistent local Python/OCP worker subprocess."""

  def __init__(
      self,
      *,
      proc: subprocess.Popen[str],
      py_bin: str,
      engine: str,
      use_new_session: bool,
      win_job_handle: int | None = None,
  ) -> None:
    self.proc = proc
    self.pid = int(proc.pid or 0)
    self.py_bin = py_bin
    self.engine = engine
    self.use_new_session = use_new_session
    self._win_job_handle: int | None = win_job_handle
    self._win_job_lock = threading.Lock()
    self.reply_queue: queue.Queue[dict[str, Any] | None] = queue.Queue(
        maxsize=_OCP_WARM_REPLY_QUEUE_MAXSIZE
    )
    self.stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
    self._stderr_lock = threading.Lock()
    self.jobs_run: int = 0
    now = _unbiased_working_clock_s()
    self.created_monotonic: float = now
    self.last_used_monotonic: float = now
    self._terminated: bool = False
    self._term_lock = threading.Lock()
    self._term_done = threading.Event()
    self._stdin_lock = threading.Lock()

    self._stdout_thread = threading.Thread(
        target=self._read_stdout_loop,
        name=f"gemcad-ocp-warm-out-{self.pid}",
        daemon=True,
    )
    self._stderr_thread = threading.Thread(
        target=self._read_stderr_loop,
        name=f"gemcad-ocp-warm-err-{self.pid}",
        daemon=True,
    )
    self._stdout_thread.start()
    self._stderr_thread.start()

  def _enqueue_eof_sentinel(self) -> None:
    """Delivers an EOF `None` sentinel without blocking on a full queue."""
    while True:
      try:
        self.reply_queue.put_nowait(None)
        return
      except queue.Full:
        try:
          self.reply_queue.get_nowait()
        except queue.Empty:
          continue

  def _read_stdout_loop(self) -> None:
    """Reads bounded JSON protocol messages from worker control stdout."""
    pipe = self.proc.stdout
    if pipe is None:
      self._enqueue_eof_sentinel()
      return
    try:
      while True:
        raw_line, truncated = _read_bounded_line(
            pipe, _OCP_WARM_CTRL_MAX_LINE_CHARS
        )
        if not raw_line:
          break
        if truncated:
          continue
        line_s = raw_line.strip()
        if not line_s:
          continue
        try:
          msg = json.loads(line_s)
        except ValueError:
          continue
        if isinstance(msg, dict):
          try:
            self.reply_queue.put_nowait(msg)
          except queue.Full:
            # Protocol desynchronized / flooded; abort loop to signal failure.
            break
    except (OSError, ValueError):
      pass
    finally:
      self._enqueue_eof_sentinel()

  def _read_stderr_loop(self) -> None:
    """Drains bounded worker control stderr lines into a locked ring buffer."""
    pipe = self.proc.stderr
    if pipe is None:
      return
    try:
      while True:
        raw_line, _ = _read_bounded_line(pipe, _OCP_WARM_STDERR_MAX_LINE_CHARS)
        if not raw_line:
          break
        with self._stderr_lock:
          self.stderr_tail.append(raw_line.rstrip("\r\n"))
    except (OSError, ValueError):
      pass

  def get_stderr_tail(self) -> str:
    """Returns a thread-safe snapshot of recent worker control stderr lines."""
    with self._stderr_lock:
      return "\n".join(self.stderr_tail)

  def is_terminated(self) -> bool:
    """Returns True once `terminate()` has been initiated on this handle."""
    with self._term_lock:
      return self._terminated

  def has_surviving_job_descendants(self) -> bool:
    """Returns True on Windows when the worker's Job Object has child procs."""
    with self._win_job_lock:
      if self._win_job_handle is None:
        return False
      return _query_windows_job_active_processes(self._win_job_handle) > 1

  def _close_win_job(self) -> None:
    """Closes the Windows Kill-On-Close Job Object handle at most once."""
    with self._win_job_lock:
      job_h = self._win_job_handle
      self._win_job_handle = None
    if job_h is not None:
      _close_windows_job_handle(job_h)

  def is_alive(self) -> bool:
    """Returns True while the worker process has not exited or terminated."""
    if self._terminated:
      return False
    if os.name == "nt":
      return self.proc.poll() is None
    # On POSIX, never reap via `proc.poll()` here because releasing the zombie
    # frees `proc.pid` for OS reuse before `terminate()` calls `killpg()`.
    if self.proc.returncode is not None or not self._stdout_thread.is_alive():
      return False
    waitid_fn = getattr(os, "waitid", None)
    p_pid = getattr(os, "P_PID", None)
    wexited = getattr(os, "WEXITED", None)
    wnohang = getattr(os, "WNOHANG", None)
    wnowait = getattr(os, "WNOWAIT", None)
    if (
        waitid_fn is not None
        and p_pid is not None
        and wexited is not None
        and wnohang is not None
        and wnowait is not None
        and self.pid > 0
    ):
      try:
        return waitid_fn(p_pid, self.pid, wexited | wnohang | wnowait) is None
      except (ChildProcessError, OSError):
        return False
    return True

  def write_request(self, req_line: str) -> bool:
    """Writes one JSON request line to worker stdin safely under `_stdin_lock`."""
    with self._stdin_lock:
      if self._terminated:
        return False
      stdin = self.proc.stdin
      if stdin is None or getattr(stdin, "closed", False):
        return False
      try:
        stdin.write(req_line)
        stdin.flush()
        return True
      except (OSError, ValueError):
        return False

  def terminate(self, grace_s: float = 0.4) -> None:
    """Cleanly shuts down or force-reaps the worker process group."""
    with self._term_lock:
      if self._terminated:
        already_terminating = True
      else:
        self._terminated = True
        already_terminating = False
    if already_terminating:
      self._term_done.wait(timeout=max(3.0, float(grace_s) + 3.0))
      return
    try:
      with self._stdin_lock:
        stdin = self.proc.stdin
        if stdin is not None and not getattr(stdin, "closed", False):
          try:
            stdin.write('{"cmd":"shutdown"}\n')
            stdin.flush()
          except (OSError, ValueError):
            pass
          try:
            stdin.close()
          except (OSError, ValueError):
            pass
      if os.name == "nt":
        if grace_s > 0.0 and self.proc.poll() is None:
          try:
            self.proc.wait(timeout=grace_s)
          except subprocess.TimeoutExpired:
            pass
        # Closing the Kill-On-Close Job Object atomically terminates the worker
        # (if still alive) and any surviving descendant processes even after a
        # clean exit or hard crash.
        self._close_win_job()
        if self.proc.poll() is None:
          try:
            self.proc.wait(timeout=0.5)
          except subprocess.TimeoutExpired:
            pass
        if self.proc.poll() is None:
          _reap_proc_group(self.proc, self.use_new_session)
          try:
            self.proc.wait(timeout=1.5)
          except subprocess.TimeoutExpired:
            pass
      else:
        # On POSIX, wait on stdout EOF and non-reaping `waitid(..., WNOWAIT)`
        # rather than `proc.wait()` so a cleanly exiting worker records its
        # real exit code while remaining an unreaped zombie pinning `proc.pid`
        # during `killpg()` of any surviving descendants.
        if grace_s > 0.0:
          grace_deadline = time.monotonic() + float(grace_s)
          self._stdout_thread.join(
              timeout=max(0.0, grace_deadline - time.monotonic())
          )
          waitid_fn = getattr(os, "waitid", None)
          p_pid = getattr(os, "P_PID", None)
          wexited = getattr(os, "WEXITED", None)
          wnohang = getattr(os, "WNOHANG", None)
          wnowait = getattr(os, "WNOWAIT", None)
          if (
              self.proc.returncode is None
              and waitid_fn is not None
              and p_pid is not None
              and wexited is not None
              and wnohang is not None
              and wnowait is not None
              and self.pid > 0
          ):
            while True:
              try:
                if (
                    waitid_fn(p_pid, self.pid, wexited | wnohang | wnowait)
                    is not None
                ):
                  break
              except (ChildProcessError, OSError):
                break
              rem_g = grace_deadline - time.monotonic()
              if rem_g <= 0.0:
                break
              time.sleep(min(0.01, rem_g))
        if self.proc.returncode is None:
          _reap_proc_group(self.proc, self.use_new_session)
        try:
          self.proc.wait(timeout=1.5)
        except subprocess.TimeoutExpired:
          pass
      for thread, pipe in (
          (self._stdout_thread, self.proc.stdout),
          (self._stderr_thread, self.proc.stderr),
      ):
        thread.join(timeout=0.5)
        if pipe is not None and not thread.is_alive():
          try:
            pipe.close()
          except (OSError, ValueError):
            pass
    finally:
      self._close_win_job()
      self._term_done.set()


def _finalize_ocp_warm_pool_state(
    map_lock: threading.Lock,
    workers: dict[tuple[str, str, str], _OcpWarmWorkerHandle],
) -> None:
  """Finalizer reaping remaining warm workers if a pool is garbage-collected."""
  with map_lock:
    handles = list(workers.values())
    workers.clear()
  for handle in handles:
    try:
      handle.terminate(grace_s=0.3)
    except Exception:  # pylint: disable=broad-exception-caught
      pass


class _OcpWarmWorkerPool:
  """Session-scoped pool of warm local Build123d/CadQuery Python workers."""

  def __init__(
      self,
      *,
      max_jobs: int = DEFAULT_OCP_WARM_WORKER_MAX_JOBS,
      idle_ttl_s: float = DEFAULT_OCP_WARM_WORKER_IDLE_TTL_S,
      ready_timeout_s: float = DEFAULT_OCP_WARM_WORKER_READY_TIMEOUT_S,
  ) -> None:
    self._max_jobs = max(1, int(max_jobs))
    self._idle_ttl_s = max(1.0, float(idle_ttl_s))
    self._ready_timeout_s = max(2.0, float(ready_timeout_s))
    self._map_lock = threading.Lock()
    self._slot_locks: dict[tuple[str, str, str], threading.Lock] = {}
    self._active_slots: set[tuple[str, str, str]] = set()
    self._workers: dict[tuple[str, str, str], _OcpWarmWorkerHandle] = {}
    self._closed = False
    self._finalizer = weakref.finalize(
        self,
        _finalize_ocp_warm_pool_state,
        self._map_lock,
        self._workers,
    )
    with _OCP_WARM_POOLS_LOCK:
      _LIVE_OCP_WARM_POOLS.add(self)

  @classmethod
  def _slot_key(cls, py_bin: str, norm_engine: str) -> tuple[str, str, str]:
    """Builds a PEP 405 venv-safe slot key preserving distinct venv symlinks."""
    abs_py = os.path.abspath(py_bin)
    return (
        os.path.normcase(os.path.realpath(os.path.dirname(abs_py))),
        os.path.normcase(os.path.realpath(abs_py)),
        norm_engine,
    )

  def _get_slot_lock(self, key: tuple[str, str, str]) -> threading.Lock:
    """Returns or creates the per-slot busy lock for `(venv_dir, py, engine)`."""
    with self._map_lock:
      lock = self._slot_locks.get(key)
      if lock is None:
        lock = threading.Lock()
        self._slot_locks[key] = lock
      return lock

  def _discard_worker(
      self,
      key: tuple[str, str, str],
      expected: _OcpWarmWorkerHandle | None,
      *,
      grace_s: float = 0.0,
  ) -> None:
    """Removes and terminates a worker handle from the pool."""
    with self._map_lock:
      cur = self._workers.get(key)
      if expected is None or cur is expected:
        self._workers.pop(key, None)
    if expected is not None:
      expected.terminate(grace_s=grace_s)

  def _spawn_and_wait_ready(
      self,
      *,
      py_bin: str,
      engine: str,
      worker_script: str,
      cwd: str,
      deadline: float,
      eff_timeout: float,
      eff_cancel: threading.Event | None,
  ) -> _OcpWarmWorkerHandle | None:
    """Spawns a warm worker subprocess and waits for its JSON `ready` event."""
    eff_env = _build_headless_cad_env(None)
    use_new_session = os.name != "nt"
    # Keep the worker's self-exit idle TTL strictly longer than the pool's
    # reuse threshold so an active pool never races the worker's idle exit.
    idle_ttl_arg = str(max(1, int(math.ceil(self._idle_ttl_s + 30.0))))
    cmd = [
        py_bin,
        worker_script,
        "--engine",
        engine,
        "--idle-ttl-s",
        idle_ttl_arg,
    ]
    try:
      proc = subprocess.Popen(
          cmd,
          cwd=cwd,
          env=eff_env,
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.PIPE,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=_windows_no_window_creationflags(),
          start_new_session=use_new_session,
      )
    except OSError:
      return None

    win_job_handle = (
        _attach_windows_kill_on_close_job(proc) if os.name == "nt" else None
    )
    try:
      handle = _OcpWarmWorkerHandle(
          proc=proc,
          py_bin=py_bin,
          engine=engine,
          use_new_session=use_new_session,
          win_job_handle=win_job_handle,
      )
    except BaseException:
      _close_windows_job_handle(win_job_handle)
      _reap_proc_group(proc, use_new_session)
      raise
    try:
      ready_deadline = min(
          deadline, _unbiased_working_clock_s() + self._ready_timeout_s
      )
      while True:
        if eff_cancel is not None and eff_cancel.is_set():
          handle.terminate(grace_s=0.0)
          raise SubprocessCancelledError(
              f"Cancelled while starting warm {engine} worker."
          )
        if self._closed:
          handle.terminate(grace_s=0.0)
          return None
        rem = ready_deadline - _unbiased_working_clock_s()
        if rem <= 0.0:
          handle.terminate(grace_s=0.0)
          err_tail = handle.get_stderr_tail()
          if _unbiased_working_clock_s() >= deadline:
            raise subprocess.TimeoutExpired(
                cmd, eff_timeout, output="", stderr=err_tail
            )
          return None
        try:
          msg = handle.reply_queue.get(timeout=min(0.05, rem))
        except queue.Empty:
          continue
        if msg is None:
          handle.terminate(grace_s=0.0)
          return None
        if msg.get("event") == "ready":
          handle.last_used_monotonic = _unbiased_working_clock_s()
          return handle
    except BaseException:
      handle.terminate(grace_s=0.0)
      raise

  def run_driver(
      self,
      *,
      py_bin: str,
      engine: str,
      driver_path: str,
      cwd: str,
      env: Mapping[str, str] | None = None,
      timeout_s: float = DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S,
      cancel_event: threading.Event | None = None,
  ) -> tuple[subprocess.CompletedProcess[str] | None, dict[str, Any]]:
    """Executes `driver_path` inside a warm worker, or returns fallback info."""
    eff_cancel = (
        cancel_event if cancel_event is not None else get_active_cancel_event()
    )
    if eff_cancel is not None and eff_cancel.is_set():
      raise SubprocessCancelledError(
          f"Cancelled before launching [{py_bin!r}, {driver_path!r}]."
      )
    if self._closed:
      return None, {"used": False, "fallback_reason": "pool_closed"}
    resolved_py = _resolve_executable_python(py_bin)
    if not resolved_py:
      return None, {"used": False, "fallback_reason": "missing_python"}
    if env:
      return None, {"used": False, "fallback_reason": "custom_env"}
    worker_script = _resolve_ocp_warm_worker_path()
    if not worker_script:
      return None, {"used": False, "fallback_reason": "worker_script_missing"}

    norm_engine = (engine or "build123d").strip().lower()
    key = self._slot_key(resolved_py, norm_engine)
    slot_lock = self._get_slot_lock(key)
    if not slot_lock.acquire(blocking=False):
      return None, {"used": False, "fallback_reason": "busy"}

    capture_dir = ""
    slot_registered = False
    in_flight_handle: _OcpWarmWorkerHandle | None = None
    try:
      with self._map_lock:
        if self._closed:
          return None, {"used": False, "fallback_reason": "pool_closed"}
        self._active_slots.add(key)
        slot_registered = True
        existing = self._workers.get(key)
      eff_timeout = max(1.0, float(timeout_s))
      deadline = _unbiased_working_clock_s() + eff_timeout
      uid = uuid.uuid4().hex[:12]
      capture_parent: str | None = None
      if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
          cand_parent = os.path.join(local_app_data, "Temp")
          try:
            pst = os.lstat(cand_parent)
            reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
            if (
                stat.S_ISDIR(pst.st_mode)
                and not stat.S_ISLNK(pst.st_mode)
                and not (getattr(pst, "st_file_attributes", 0) & reparse_flag)
            ):
              capture_parent = cand_parent
          except OSError:
            pass
      capture_dir = tempfile.mkdtemp(
          prefix=f"gemcad_ocp_warm_{uid}_", dir=capture_parent
      )
      if os.name != "nt":
        try:
          os.chmod(capture_dir, 0o700)
        except OSError:
          pass
      handle: _OcpWarmWorkerHandle | None = None
      was_warm = False
      if existing is not None:
        idle_s = _unbiased_working_clock_s() - existing.last_used_monotonic
        if (
            existing.is_alive()
            and existing.jobs_run < self._max_jobs
            and idle_s <= self._idle_ttl_s
        ):
          handle = existing
          was_warm = True
        else:
          self._discard_worker(key, existing)

      for attempt in range(2):
        stdout_path = os.path.join(capture_dir, f"out_{attempt}.log")
        stderr_path = os.path.join(capture_dir, f"err_{attempt}.log")
        if handle is None:
          handle = self._spawn_and_wait_ready(
              py_bin=resolved_py,
              engine=norm_engine,
              worker_script=worker_script,
              cwd=cwd,
              deadline=deadline,
              eff_timeout=eff_timeout,
              eff_cancel=eff_cancel,
          )
          if handle is None:
            return None, {"used": False, "fallback_reason": "spawn_failed"}
          in_flight_handle = handle
          with self._map_lock:
            if self._closed:
              closed_now = True
            else:
              self._workers[key] = handle
              closed_now = False
          if closed_now:
            handle.terminate(grace_s=0.0)
            in_flight_handle = None
            return None, {"used": False, "fallback_reason": "pool_closed"}
          was_warm = False

        job_id = f"ocp_{uid}_{attempt}"
        req_line = (
            json.dumps({
                "job_id": job_id,
                "driver_path": driver_path,
                "cwd": cwd,
                "stdout_path": stdout_path,
                "stderr_path": stderr_path,
            })
            + "\n"
        )
        in_flight_handle = handle
        if not handle.write_request(req_line):
          self._discard_worker(key, handle)
          in_flight_handle = None
          handle = None
          if attempt == 0 and was_warm and not self._closed:
            continue
          return None, {"used": False, "fallback_reason": "write_failed"}

        # Request sent cleanly; wait for completion without retrying crashes.
        job_started = False
        warm_sink = get_active_liveness_sink()
        warm_mon = None
        warm_last_sample_m = _unbiased_working_clock_s()
        if _process_liveness is not None and warm_sink is not None:
          warm_pid = int(getattr(handle.proc, "pid", 0) or 0)
          warm_mon = _process_liveness.ProcessTreeActivityMonitor(
              engine=f"ocp_warm_{norm_engine}",
              root_pid=warm_pid,
              idle_stall_timeout_s=None,
          )
          if warm_pid > 0:
            warm_sink["liveness"] = warm_mon.record_sample(
                _process_liveness.sample_process_tree_activity(warm_pid),
                output_bytes=0,
            )
        while True:
          if eff_cancel is not None and eff_cancel.is_set():
            self._discard_worker(key, handle)
            in_flight_handle = None
            raise SubprocessCancelledError(
                f"Cancelled execution of [{resolved_py!r}, {driver_path!r}]."
            )
          if isinstance(warm_sink, Mapping):
            ext_dl = warm_sink.get("deadline_mono")
            if isinstance(ext_dl, (int, float)) and float(ext_dl) > deadline:
              deadline = float(ext_dl)
              ext_to = warm_sink.get("timeout_s")
              if (
                  isinstance(ext_to, (int, float))
                  and float(ext_to) > eff_timeout
              ):
                eff_timeout = float(ext_to)
          now_m = _unbiased_working_clock_s()
          rem = deadline - now_m
          if rem <= 0.0:
            self._discard_worker(key, handle)
            in_flight_handle = None
            out_s = _read_text_best_effort(stdout_path)
            err_s = _read_text_best_effort(stderr_path)
            raise subprocess.TimeoutExpired(
                [resolved_py, driver_path],
                eff_timeout,
                output=out_s,
                stderr=err_s,
            )
          if (
              warm_mon is not None
              and warm_sink is not None
              and _process_liveness is not None
              and (now_m - warm_last_sample_m) >= 1.0
          ):
            warm_last_sample_m = now_m
            out_b = 0
            for p_chk in (stdout_path, stderr_path):
              if os.path.isfile(p_chk):
                try:
                  out_b += os.path.getsize(p_chk)
                except OSError:
                  pass
            warm_snap = warm_mon.record_sample(
                _process_liveness.sample_process_tree_activity(
                    int(getattr(handle.proc, "pid", 0) or 0)
                ),
                output_bytes=out_b,
            )
            warm_sink["liveness"] = warm_snap
          try:
            msg = handle.reply_queue.get(timeout=min(0.05, rem))
          except queue.Empty:
            continue
          if msg is None:
            if eff_cancel is not None and eff_cancel.is_set():
              self._discard_worker(key, handle)
              in_flight_handle = None
              raise SubprocessCancelledError(
                  f"Cancelled execution of [{resolved_py!r}, {driver_path!r}]."
              )
            # Check external pool termination BEFORE `_discard_worker()` sets
            # `handle._terminated`, so `close_all()` reports cancellation while
            # `drain_idle()` + genuine crash still reports `crashed=True`.
            terminated_by_pool = handle.is_terminated()
            # Give a reused worker that exited before `started` a brief grace
            # window to complete exit(0) so a clean idle exit is not clobbered
            # with SIGKILL / Job close before checking `proc.returncode == 0`.
            if (
                attempt == 0
                and was_warm
                and not job_started
                and not terminated_by_pool
            ):
              discard_grace_s = 0.5
            else:
              discard_grace_s = 0.0
            # Discard/terminate first so killpg runs while POSIX PID is pinned
            # and `_stderr_thread` + `proc.wait()` finish before reading state.
            self._discard_worker(key, handle, grace_s=discard_grace_s)
            in_flight_handle = None
            with self._map_lock:
              pool_closed = self._closed
            if pool_closed and terminated_by_pool:
              return None, {"used": False, "fallback_reason": "pool_closed"}
            # Clean idle exit before driver execution started: safely respawn.
            if (
                attempt == 0
                and was_warm
                and not job_started
                and not pool_closed
                and handle.proc.returncode == 0
            ):
              handle = None
              break
            crash_rc = handle.proc.returncode
            # Reused warm worker hit a native C/C++ crash (e.g. OCCT heap
            # corruption from prior runs): it was discarded above, so fall back
            # once to a clean isolated cold subprocess within the remaining
            # deadline. Keep fresh-worker and non-crash exit behavior unchanged.
            if (
                attempt == 0
                and was_warm
                and not pool_closed
                and not terminated_by_pool
                and _is_native_crash_returncode(crash_rc)
            ):
              return None, {
                  "used": False,
                  "fallback_reason": "warm_worker_crashed",
              }
            err_tail = handle.get_stderr_tail()
            out_s = _read_text_best_effort(stdout_path)
            err_s = _read_text_best_effort(stderr_path)
            if not err_s and err_tail:
              err_s = err_tail
            eff_rc = (
                int(crash_rc) if (crash_rc is not None and crash_rc != 0) else 1
            )
            if not err_s:
              if _is_native_crash_returncode(eff_rc):
                err_s = _format_native_cad_kernel_crash_message(
                    norm_engine, eff_rc
                )
              else:
                err_s = (
                    f"Warm {norm_engine} worker exited unexpectedly"
                    f" (returncode={eff_rc})."
                )
            return (
                subprocess.CompletedProcess(
                    args=[resolved_py, driver_path],
                    returncode=eff_rc,
                    stdout=out_s,
                    stderr=err_s,
                ),
                {
                    "used": True,
                    "reused": was_warm,
                    "worker_pid": handle.pid,
                    "crashed": True,
                },
            )
          if msg.get("event") == "started" and msg.get("job_id") == job_id:
            job_started = True
            continue
          if msg.get("event") == "done" and msg.get("job_id") == job_id:
            try:
              rc = int(msg.get("returncode", 0))
              exec_s = float(msg.get("exec_s", 0.0) or 0.0)
            except (TypeError, ValueError):
              self._discard_worker(key, handle)
              in_flight_handle = None
              return None, {"used": False, "fallback_reason": "malformed_reply"}
            handle.jobs_run += 1
            handle.last_used_monotonic = _unbiased_working_clock_s()
            out_s = _read_text_best_effort(stdout_path)
            err_s = _read_text_best_effort(stderr_path)
            should_recycle = (
                bool(msg.get("recycle"))
                or handle.jobs_run >= self._max_jobs
                or handle.has_surviving_job_descendants()
            )
            meta = {
                "used": True,
                "reused": was_warm,
                "worker_pid": handle.pid,
                "exec_s": exec_s,
                "jobs_run": handle.jobs_run,
                "recycled": should_recycle,
            }
            if self._closed or should_recycle:
              self._discard_worker(
                  key, handle, grace_s=0.3 if should_recycle else 0.0
              )
            in_flight_handle = None
            return (
                subprocess.CompletedProcess(
                    args=[resolved_py, driver_path],
                    returncode=rc,
                    stdout=out_s,
                    stderr=err_s,
                ),
                meta,
            )
      return None, {"used": False, "fallback_reason": "spawn_failed"}
    finally:
      if in_flight_handle is not None:
        self._discard_worker(key, in_flight_handle, grace_s=0.0)
      if capture_dir:
        shutil.rmtree(capture_dir, ignore_errors=True)
      leftover: _OcpWarmWorkerHandle | None = None
      with self._map_lock:
        if slot_registered:
          self._active_slots.discard(key)
          if self._closed:
            leftover = self._workers.pop(key, None)
      slot_lock.release()
      if leftover is not None:
        leftover.terminate(grace_s=0.3)

  def drain_idle(self) -> None:
    """Closes the pool and terminates idle workers without killing active jobs."""
    with self._map_lock:
      self._closed = True
      idle_handles: list[_OcpWarmWorkerHandle] = []
      for key in list(self._workers):
        if key not in self._active_slots:
          idle_handles.append(self._workers.pop(key))
    for handle in idle_handles:
      handle.terminate(grace_s=0.3)

  def close_all(self) -> None:
    """Terminates all warm workers owned by this pool."""
    with self._map_lock:
      self._closed = True
      handles = list(self._workers.values())
      self._workers.clear()
    self._finalizer.detach()
    for handle in handles:
      handle.terminate(grace_s=0.3)


def _shutdown_all_ocp_warm_pools() -> None:
  """Best-effort interpreter-exit cleanup for all live OCP warm worker pools."""
  with _OCP_WARM_POOLS_LOCK:
    pools = list(_LIVE_OCP_WARM_POOLS)
  for pool in pools:
    try:
      pool.close_all()
    except Exception:  # pylint: disable=broad-exception-caught
      pass


atexit.register(_shutdown_all_ocp_warm_pools)


def _parse_enclosure_solid_indices(raw: Any) -> list[int] | None:
  """Parses optional enclosure solid indices from list/tuple/CSV/JSON."""
  if raw is None:
    return None
  if isinstance(raw, str):
    txt = raw.strip()
    if not txt:
      return None
    if txt.startswith("["):
      parsed = json.loads(txt)
      if not isinstance(parsed, list):
        raise ValueError("enclosure_solid_indices JSON must be a list of ints.")
      return [int(v) for v in parsed]
    return [int(tok.strip()) for tok in txt.split(",") if tok.strip()]
  if isinstance(raw, (list, tuple, set)):
    return [int(v) for v in raw]
  raise ValueError(
      f"Unsupported enclosure_solid_indices type: {type(raw).__name__}"
  )


def _parse_expected_parts(raw: Any) -> list[str]:
  """Parses optional expected part names from list/tuple/CSV/JSON."""
  if raw is None:
    return []
  if isinstance(raw, str):
    txt = raw.strip()
    if not txt:
      return []
    if txt.startswith("["):
      try:
        parsed = json.loads(txt)
        if isinstance(parsed, list):
          return [str(v).strip() for v in parsed if str(v).strip()]
      except ValueError:
        pass
    return [tok.strip() for tok in txt.split(",") if tok.strip()]
  if isinstance(raw, (list, tuple)):
    return [str(v).strip() for v in raw if str(v).strip()]
  return [str(raw).strip()] if str(raw).strip() else []


def _normalize_part_label(raw: str) -> str:
  stem = os.path.basename(str(raw or "").strip())
  for ext in (".step", ".stp", ".stl", ".fcstd"):
    if stem.lower().endswith(ext):
      stem = stem[: -len(ext)]
      break
  return re.sub(r"[^a-z0-9]+", "_", stem.lower()).strip("_")


_STEP_ENTITY_LABEL_RE = re.compile(
    r"(?:MANIFOLD_SOLID_BREP|PRODUCT|SHAPE_REPRESENTATION|NEXT_ASSEMBLY_USAGE_OCCURRENCE)\s*\(\s*'([^']*)'"
)
_GENERIC_PART_LABELS = frozenset({
    "",
    "none",
    "target",
    "compound",
    "solid",
    "part",
    "shape",
    "workplane",
    "assembly",
    "open_cascade_step_translator",
})


def _extract_step_entity_labels(step_path: str) -> list[str]:
  """Extracts non-generic named solid/product labels from an ISO-10303 STEP file."""
  if not step_path or not os.path.isfile(step_path):
    return []
  try:
    text = pathlib.Path(step_path).read_text(encoding="utf-8", errors="ignore")
  except OSError:
    return []
  labels: list[str] = []
  for match in _STEP_ENTITY_LABEL_RE.finditer(text):
    raw_lbl = match.group(1).strip()
    norm = _normalize_part_label(raw_lbl)
    if (
        norm
        and norm not in _GENERIC_PART_LABELS
        and not norm.startswith("open_cascade_step_translator")
    ):
      labels.append(raw_lbl)
  return labels


def _evaluate_part_completion(
    expected_parts: Sequence[str],
    *,
    named_labels: Sequence[str] = (),
    step_path: str = "",
    stl_path: str = "",
    work_dir: str = "",
) -> dict[str, Any]:
  """Compares expected part names against exported STEP/STL and named solid labels."""
  exp_list = [str(p).strip() for p in expected_parts if str(p).strip()]
  raw_observed: list[str] = []
  for lbl in named_labels:
    s = str(lbl or "").strip()
    if s and _normalize_part_label(s) not in _GENERIC_PART_LABELS:
      raw_observed.append(s)
  raw_observed.extend(_extract_step_entity_labels(step_path))
  for p in (step_path, stl_path):
    if p and os.path.isfile(p):
      raw_observed.append(os.path.basename(p))
  if work_dir and os.path.isdir(work_dir):
    try:
      for entry in os.listdir(work_dir):
        if entry.startswith("_"):
          continue
        if entry.lower().endswith((".step", ".stp", ".stl")):
          raw_observed.append(entry)
    except OSError:
      pass

  obs_norms = [
      n for n in (_normalize_part_label(v) for v in raw_observed)
      if n and n not in _GENERIC_PART_LABELS
  ]

  def _is_matched(exp_norm: str) -> bool:
    if not exp_norm:
      return False
    for obs in obs_norms:
      if (
          obs == exp_norm
          or obs.startswith(exp_norm + "_")
          or obs.endswith("_" + exp_norm)
          or f"_{exp_norm}_" in obs
      ):
        return True
    return False

  matched: list[str] = []
  missing: list[str] = []
  for exp in exp_list:
    if _is_matched(_normalize_part_label(exp)):
      matched.append(exp)
    else:
      missing.append(exp)

  if not missing:
    status = "complete"
  elif matched:
    status = "partial"
  else:
    status = "incomplete"

  return {
      "expected_part_count": len(exp_list),
      "built_part_count": len(matched),
      "missing_parts": missing,
      "matched_parts": matched,
      "completion_status": status,
      "observed_labels": sorted(set(raw_observed))[:100],
  }


class OpenSourceCadStatefulSession:
  """Stateful zero-license open-source CAD, ECAD, and CAE/FEA session.

  Manages an isolated scratch workspace per conversation and dispatches tool
  invocations directly to real open-source CAD/CAE/ECAD kernels on local Linux
  Cloudtops, XBox Debian/Emerald containers, or Windows workstations.
  """

  def __init__(
      self,
      scratch_dir: str = "",
      backend: str = "local",
      xbox_exec_prefix: Sequence[str] | None = None,
  ) -> None:
    """Initializes the open-source CAD session and scratch workspace.

    Args:
      scratch_dir: Optional directory for session CAD/FEA/PCB artifacts; when
        empty, uses deterministic
        `/tmp/gemcad_opensource_sessions_<uid>/default` (isolated under
        `TEST_TMPDIR` in tests).
      backend: Execution target (`'local'` or `'xbox'`).
      xbox_exec_prefix: Optional command prefix (e.g. `['docker', 'exec', '-i',
        'cid']`) used when `backend == 'xbox'` from outside the container.
    """
    if scratch_dir:
      os.makedirs(scratch_dir, exist_ok=True)
      self.scratch_dir = os.path.abspath(scratch_dir)
    else:
      self.scratch_dir = _resolve_persistent_session_dir("default")

    self.local_workspace_dir = self.scratch_dir
    ext_mode = _is_external_mode()
    norm_backend = backend.strip().lower() or "local"
    if ext_mode and norm_backend == "xbox":
      raise ValueError(
          "Backend 'xbox' is unavailable in external mode; use 'local'."
      )
    self.backend = norm_backend
    env_prefix = (
        ""
        if ext_mode
        else os.environ.get("GEMCAD_OS_XBOX_EXEC_PREFIX", "").strip()
    )
    if ext_mode:
      self.xbox_exec_prefix: tuple[str, ...] = ()
    elif xbox_exec_prefix is not None:
      self.xbox_exec_prefix = tuple(xbox_exec_prefix)
    elif env_prefix and self.backend == "xbox":
      self.xbox_exec_prefix = tuple(shlex.split(env_prefix))
    else:
      self.xbox_exec_prefix = ()

    self.active_step_path: str = ""
    self.active_fcstd_path: str = ""
    self.active_stl_path: str = ""
    self.active_pcb_path: str = ""
    self.active_blend_path: str = ""
    self.active_render_png_path: str = ""
    self.jobs_completed: int = 0
    self._closed: bool = False
    self._state_lock = threading.Lock()
    self._module_probe_cache: dict[tuple[str, str], dict[str, Any]] = {}
    self._consecutive_user_code_timeouts: dict[str, int] = {}
    self._cq_jobs_lock = threading.Lock()
    self._cq_async_jobs: dict[str, dict[str, Any]] = {}
    self._cq_async_job_order: list[str] = []
    self._reported_failed_job_ids: collections.OrderedDict[str, None] = (
        collections.OrderedDict()
    )
    self._ocp_warm_pool: _OcpWarmWorkerPool | None = None

  def _get_ocp_warm_pool(self) -> _OcpWarmWorkerPool | None:
    """Returns or lazily creates the session-scoped warm OCP worker pool."""
    stale_pool: Any = None
    with self._state_lock:
      if self._closed:
        return None
      pool = getattr(self, "_ocp_warm_pool", None)
      if pool is None or not isinstance(pool, _OcpWarmWorkerPool):
        stale_pool = pool
        pool = _OcpWarmWorkerPool()
        self._ocp_warm_pool = pool
    if stale_pool is not None:
      drain_fn = getattr(stale_pool, "drain_idle", None) or getattr(
          stale_pool, "close_all", None
      )
      if callable(drain_fn):
        try:
          drain_fn()
        except Exception:  # pylint: disable=broad-exception-caught
          pass
    return pool

  def _can_use_ocp_warm_worker(self, py_bin: str) -> bool:
    """Returns True when local warm OCP worker reuse is safe and enabled."""
    if not _is_ocp_warm_worker_enabled():
      return False
    with self._state_lock:
      is_closed = self._closed
    if is_closed or self.backend != "local" or self.xbox_exec_prefix:
      return False
    if (
        getattr(self.run_cmd_checked, "__func__", None)
        is not OpenSourceCadStatefulSession.run_cmd_checked
    ):
      return False
    if (
        getattr(self._run_cmd, "__func__", None)
        is not OpenSourceCadStatefulSession._run_cmd
    ):
      return False
    if (
        getattr(OpenSourceCadStatefulSession.run_cmd_checked, "__module__", "")
        != __name__
        or getattr(OpenSourceCadStatefulSession._run_cmd, "__module__", "")
        != __name__
    ):
      return False
    if (
        not isinstance(subprocess.Popen, type)
        or getattr(subprocess.Popen, "__module__", "") != "subprocess"
    ):
      return False
    if not _resolve_executable_python(py_bin):
      return False
    return bool(_resolve_ocp_warm_worker_path())

  def _run_ocp_driver_checked(
      self,
      *,
      py_bin: str,
      engine: str,
      driver_path: str,
      timeout_s: float | None,
      remediation: str,
      cwd: str | None = None,
      env: Mapping[str, str] | None = None,
      cancel_event: threading.Event | None = None,
  ) -> tuple[
      subprocess.CompletedProcess[str] | None,
      dict[str, Any] | None,
      dict[str, Any],
  ]:
    """Runs an OCP driver in a warm worker when eligible, else cold subprocess."""
    tool_name = "cadquery_or_build123d_execute"
    with self._state_lock:
      is_closed_now = self._closed
    if is_closed_now:
      return (
          None,
          {
              "status": "cancelled",
              "tool": tool_name,
              "cancelled": True,
              "error": f"{tool_name} cancelled because session was closed.",
          },
          {},
      )
    if not self._can_use_ocp_warm_worker(py_bin):
      proc, err = self.run_cmd_checked(
          [py_bin, driver_path],
          tool_name=tool_name,
          cwd=cwd,
          env=env,
          timeout_s=timeout_s,
          remediation=remediation,
          cancel_event=cancel_event,
      )
      return proc, err, {}

    eff_cancel = (
        cancel_event if cancel_event is not None else get_active_cancel_event()
    )
    if eff_cancel is not None and eff_cancel.is_set():
      return (
          None,
          {
              "status": "cancelled",
              "tool": tool_name,
              "cancelled": True,
              "error": f"{tool_name} cancelled by client request.",
          },
          {},
      )
    eff_timeout = _resolve_tool_watchdog(
        timeout_s, DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S
    )
    deadline = _unbiased_working_clock_s() + eff_timeout
    resolved_py = _resolve_executable_python(py_bin)
    pool = self._get_ocp_warm_pool() if resolved_py else None
    if pool is not None:
      try:
        proc, warm_meta = pool.run_driver(
            py_bin=resolved_py,
            engine=engine,
            driver_path=driver_path,
            cwd=cwd or self.scratch_dir,
            timeout_s=eff_timeout,
            cancel_event=eff_cancel,
        )
        if proc is not None:
          return proc, None, warm_meta
      except SubprocessCancelledError as exc:
        return (
            None,
            {
                "status": "cancelled",
                "tool": tool_name,
                "cancelled": True,
                "error": str(exc) or f"{tool_name} cancelled.",
            },
            {},
        )
      except subprocess.TimeoutExpired as exc:
        raw_out = exc.output
        raw_err = exc.stderr
        out_s = (
            raw_out.decode("utf-8", errors="replace")
            if isinstance(raw_out, (bytes, bytearray))
            else str(raw_out or "")
        )
        err_s = (
            raw_err.decode("utf-8", errors="replace")
            if isinstance(raw_err, (bytes, bytearray))
            else str(raw_err or "")
        )
        reported_to = round(
            max(float(eff_timeout or 0.0), float(exc.timeout or 0.0)), 2
        )
        payload: dict[str, Any] = {
            "status": "error",
            "tool": tool_name,
            "timed_out": True,
            "timeout_s": reported_to,
            "stdout": _strip_vtk_noise_lines(out_s)[-2000:],
            "stderr": err_s[-2000:],
            "error": f"{tool_name} timed out after {round(reported_to, 1)}s.",
        }
        if remediation:
          payload["remediation"] = remediation
        return None, payload, {}

    # Busy warm worker or boot failure: transparently fall back to cold run
    # using only the remaining tool watchdog budget, unless the session was
    # closed or cancelled concurrently.
    with self._state_lock:
      is_closed_now = self._closed
    if is_closed_now or (eff_cancel is not None and eff_cancel.is_set()):
      return (
          None,
          {
              "status": "cancelled",
              "tool": tool_name,
              "cancelled": True,
              "error": (
                  f"{tool_name} cancelled because session was closed."
                  if is_closed_now
                  else f"{tool_name} cancelled by client request."
              ),
          },
          {},
      )
    active_sink = get_active_liveness_sink()
    if isinstance(active_sink, Mapping):
      ext_dl = active_sink.get("deadline_mono")
      if isinstance(ext_dl, (int, float)) and float(ext_dl) > deadline:
        deadline = float(ext_dl)
        ext_to = active_sink.get("timeout_s")
        if isinstance(ext_to, (int, float)) and float(ext_to) > eff_timeout:
          eff_timeout = float(ext_to)
    remaining_s = deadline - _unbiased_working_clock_s()
    if remaining_s <= 0.0:
      reported_to = round(float(eff_timeout), 2)
      timeout_payload: dict[str, Any] = {
          "status": "error",
          "tool": tool_name,
          "timed_out": True,
          "timeout_s": reported_to,
          "stdout": "",
          "stderr": "",
          "error": f"{tool_name} timed out after {round(reported_to, 1)}s.",
      }
      if remediation:
        timeout_payload["remediation"] = remediation
      return None, timeout_payload, {}
    proc, err = self.run_cmd_checked(
        [py_bin, driver_path],
        tool_name=tool_name,
        cwd=cwd,
        env=env,
        timeout_s=remaining_s,
        remediation=remediation,
        cancel_event=cancel_event,
    )
    return proc, err, {}

  def close(self) -> None:
    """Marks the session closed while preserving user-accessible output files."""
    with self._state_lock:
      self._closed = True
      pool = getattr(self, "_ocp_warm_pool", None)
      self._ocp_warm_pool = None
    with self._cq_jobs_lock:
      active_entries = list(self._cq_async_jobs.values())
    for entry in active_entries:
      ev = entry.get("cancel_event")
      if isinstance(ev, threading.Event):
        ev.set()
    if pool is not None and hasattr(pool, "close_all"):
      pool.close_all()

  @staticmethod
  def _read_cadquery_phase_snapshot(
      phase_json_path: str,
      step_path: str = "",
      run_start_ts: float = 0.0,
  ) -> dict[str, Any]:
    """Reads live OCCT phase timings and partial STEP status from disk."""
    snap: dict[str, Any] = {"phase": "running", "driver_timings_s": {}}
    if phase_json_path and os.path.isfile(phase_json_path):
      try:
        raw_p = json.loads(
            pathlib.Path(phase_json_path).read_text(encoding="utf-8")
        )
        if isinstance(raw_p, dict):
          if raw_p.get("phase"):
            snap["phase"] = str(raw_p["phase"])
          if isinstance(raw_p.get("timings_s"), dict):
            snap["driver_timings_s"] = dict(raw_p["timings_s"])
      except (OSError, ValueError):
        pass
    if step_path and os.path.isfile(step_path):
      try:
        st = os.stat(step_path)
        if st.st_size > 0 and (
            run_start_ts <= 0.0 or st.st_mtime >= (run_start_ts - 1.0)
        ):
          snap["partial_step_path"] = os.path.abspath(step_path)
          snap["partial_step_bytes"] = int(st.st_size)
      except OSError:
        pass
    return snap

  def _os_async_jobs_dir(self) -> pathlib.Path:
    """Returns shared owner-only dir for disk-persisted open-source CAD jobs."""
    return (
        pathlib.Path(os.path.dirname(os.path.abspath(self.scratch_dir)))
        / "_os_cad_async_jobs"
    )

  @staticmethod
  def _safe_os_job_stem(job_id: str) -> str:
    """Sanitizes an async job ID into a safe filename stem."""
    clean = re.sub(r"[^A-Za-z0-9._-]+", "_", str(job_id or "").strip())[:96]
    if not clean or clean in (".", ".."):
      return ""
    return clean

  def _persist_os_async_job_json(
      self, job_id: str, suffix: str, data: Mapping[str, Any]
  ) -> None:
    """Atomically persists an async job manifest or result JSON to disk."""
    stem = self._safe_os_job_stem(job_id)
    if not stem:
      return
    jobs_dir = self._os_async_jobs_dir()
    try:
      jobs_dir.mkdir(parents=True, exist_ok=True)
      try:
        os.chmod(jobs_dir, 0o700)
      except OSError:
        pass
      target = jobs_dir / f"{stem}{suffix}"
      tmp_f = jobs_dir / f".{stem}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp"
      tmp_f.write_text(json.dumps(dict(data), default=str), encoding="utf-8")
      try:
        os.chmod(tmp_f, 0o600)
      except OSError:
        pass
      os.replace(tmp_f, target)
      cutoff = time.time() - 86400.0
      for old_p in jobs_dir.glob("*.json"):
        try:
          if old_p != target and old_p.stat().st_mtime < cutoff:
            old_p.unlink()
        except OSError:
          pass
    except OSError:
      pass

  def _load_os_async_job_disk(
      self, job_id: str
  ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Loads persisted `(manifest, result_payload)` for `job_id` from disk."""
    stem = self._safe_os_job_stem(job_id)
    if not stem:
      return None, None
    jobs_dir = self._os_async_jobs_dir()
    manifest: dict[str, Any] | None = None
    result_payload: dict[str, Any] | None = None
    res_p = jobs_dir / f"{stem}.result.json"
    if res_p.is_file():
      try:
        parsed_res = json.loads(res_p.read_text(encoding="utf-8"))
        if isinstance(parsed_res, dict):
          result_payload = parsed_res
      except (OSError, ValueError):
        pass
    man_p = jobs_dir / f"{stem}.json"
    if man_p.is_file():
      try:
        parsed_man = json.loads(man_p.read_text(encoding="utf-8"))
        if isinstance(parsed_man, dict):
          manifest = parsed_man
      except (OSError, ValueError):
        pass
    return manifest, result_payload

  def _register_cadquery_async_job(
      self, job_id: str, entry: dict[str, Any]
  ) -> None:
    """Stores an active async CadQuery/Build123d/FreeCAD/CalculiX job and persists it."""
    with self._cq_jobs_lock:
      self._cq_async_jobs[job_id] = entry
      self._cq_async_job_order.append(job_id)
      while len(self._cq_async_job_order) > _MAX_CADQUERY_ASYNC_JOBS:
        oldest_id = self._cq_async_job_order[0]
        oldest = self._cq_async_jobs.get(oldest_id)
        if oldest is not None:
          done_ev = oldest.get("done_event")
          if isinstance(done_ev, threading.Event) and not done_ev.is_set():
            break
        self._cq_async_job_order.pop(0)
        self._cq_async_jobs.pop(oldest_id, None)
    progress_meta = entry.get("progress_meta")
    meta_dict = progress_meta if isinstance(progress_meta, Mapping) else {}
    manifest: dict[str, Any] = {
        "job_id": job_id,
        "tool": str(entry.get("tool") or "cadquery_or_build123d_execute"),
        "engine": str(meta_dict.get("engine") or entry.get("engine") or "auto"),
        "scratch_dir": self.scratch_dir,
        "started_epoch": time.time(),
        "sync_wait_s": float(entry.get("sync_wait_s") or 0.0),
        "timeout_s": float(entry.get("timeout_s") or 0.0),
        "phase_json_path": str(meta_dict.get("phase_json_path") or ""),
        "step_path": str(meta_dict.get("step_path") or ""),
        "run_start_ts": float(meta_dict.get("run_start_ts") or 0.0),
    }
    for extra_k in ("phase", "sta_path", "dat_path", "frd_path", "inp_path"):
      if meta_dict.get(extra_k):
        manifest[extra_k] = str(meta_dict[extra_k])
    self._persist_os_async_job_json(job_id, ".json", manifest)

  def _build_cadquery_in_progress_payload(
      self,
      job_id: str,
      entry: Mapping[str, Any],
      *,
      wait_s: float | None = None,
      timeout_extended: bool = False,
  ) -> dict[str, Any]:
    """Builds a non-error in_progress payload with live phase, budget & liveness."""
    progress_meta = entry.get("progress_meta")
    meta_dict = progress_meta if isinstance(progress_meta, Mapping) else {}
    tool_lbl = str(entry.get("tool") or "cadquery_or_build123d_execute")
    engine_lbl = str(meta_dict.get("engine") or entry.get("engine") or "auto")
    _, _, poll_prefix = _async_tool_meta(tool_lbl)
    phase_snap = self._read_cadquery_phase_snapshot(
        str(meta_dict.get("phase_json_path") or ""),
        step_path=str(meta_dict.get("step_path") or ""),
        run_start_ts=float(meta_dict.get("run_start_ts") or 0.0),
    )
    ccx_progress: dict[str, Any] = {}
    if tool_lbl == "calculix_gmsh_run_fea":
      ccx_progress = _read_calculix_progress_snapshot(
          sta_path=str(meta_dict.get("sta_path") or ""),
          dat_path=str(meta_dict.get("dat_path") or ""),
          stdout_tail=str(meta_dict.get("stdout_tail") or ""),
      )
    now_m = _unbiased_working_clock_s()
    started_m = float(entry.get("started_mono") or now_m)
    elapsed_s = round(max(0.0, now_m - started_m), 2)
    eff_timeout_s = round(
        max(
            float(entry.get("timeout_s") or 0.0),
            float(meta_dict.get("timeout_s") or 0.0),
        ),
        2,
    )
    deadline_raw = entry.get("deadline_mono") or meta_dict.get("deadline_mono")
    if isinstance(deadline_raw, (int, float)) and float(deadline_raw) > 0.0:
      remaining_s = round(max(0.0, float(deadline_raw) - now_m), 2)
    else:
      remaining_s = round(max(0.0, eff_timeout_s - elapsed_s), 2)
    reported_wait_s = (
        float(entry.get("sync_wait_s") or 0.0)
        if wait_s is None
        else float(wait_s)
    )
    cur_phase = str(
        meta_dict.get("phase") or phase_snap.get("phase") or "running"
    )
    raw_liveness = meta_dict.get("liveness")
    if isinstance(raw_liveness, Mapping):
      liveness_snap: dict[str, Any] = dict(raw_liveness)
      liveness_snap.setdefault("engine", engine_lbl)
      liveness_snap.setdefault("state", "unknown")
      liveness_snap.setdefault(
          "process_working", liveness_snap.get("state") == "computing"
      )
      liveness_snap.setdefault("cpu_delta_s", 0.0)
      liveness_snap.setdefault("io_delta_bytes", 0)
      if "rss_bytes" not in liveness_snap:
        rss_mb_val = float(liveness_snap.get("rss_mb") or 0.0)
        liveness_snap["rss_bytes"] = int(round(rss_mb_val * 1024 * 1024))
      if "idle_s" not in liveness_snap:
        liveness_snap["idle_s"] = round(
            float(liveness_snap.get("idle_streak_s") or 0.0), 2
        )
      liveness_snap["phase"] = cur_phase
    else:
      liveness_snap = {
          "engine": engine_lbl,
          "state": "unknown",
          "metrics_available": False,
          "process_working": False,
          "cpu_delta_s": 0.0,
          "io_delta_bytes": 0,
          "rss_bytes": 0,
          "idle_s": 0.0,
          "phase": cur_phase,
      }
    proc_working = bool(liveness_snap.get("process_working"))
    live_clause = (
        _process_liveness.format_in_progress_liveness_summary(liveness_snap)
        if _process_liveness is not None
        else ""
    )
    ccx_clause = _format_calculix_progress_clause(ccx_progress)
    budget_note = ""
    if eff_timeout_s > 0.0 and remaining_s <= _CADQUERY_LOW_BUDGET_WARN_S:
      suggested_to = min(
          int(MAX_CADQUERY_POLL_TIMEOUT_EXTENSION_S),
          max(
              int(DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S),
              int(round(eff_timeout_s * 2.0)),
          ),
      )
      if proc_working:
        budget_note = (
            f" Watchdog budget: {remaining_s:.1f}s remaining of"
            f" {eff_timeout_s:.1f}s (`timeout_s`); because `process_working`"
            " is True, extend the live deadline by passing a larger"
            f" `timeout_s` on poll (e.g. `{poll_prefix}"
            f"job_id={job_id!r}, sync_wait_s=15, timeout_s={suggested_to})`)."
        )
      else:
        budget_note = (
            f" Watchdog budget: {remaining_s:.1f}s remaining of"
            f" {eff_timeout_s:.1f}s (`timeout_s`); pass a larger `timeout_s`"
            " on poll if the job is legitimately still working, or"
            f" `cancel_job_id={job_id!r}` to abort if stalled."
        )
    if live_clause:
      if liveness_snap.get("state") == "computing":
        remediation_txt = (
            f"{engine_lbl} job ({job_id}) is in phase {cur_phase!r}"
            f" ({elapsed_s:.1f}s elapsed) and is {live_clause}.{ccx_clause}"
            f" Keep waiting -- poll `{poll_prefix}job_id={job_id!r},"
            f" sync_wait_s=15)` without re-submitting.{budget_note}"
        )
      else:
        remediation_txt = (
            f"{engine_lbl} job ({job_id}) is in phase {cur_phase!r}"
            f" ({elapsed_s:.1f}s elapsed) and is {live_clause}.{ccx_clause}"
            f" Poll `{poll_prefix}job_id={job_id!r}, sync_wait_s=15)`"
            f" or pass `cancel_job_id={job_id!r}` to abort if"
            f" wedged.{budget_note}"
        )
    else:
      abort_target = (
          "a diverging or hung solve"
          if tool_lbl == "calculix_gmsh_run_fea"
          else "a hung OCCT loop"
      )
      remediation_txt = (
          f"{engine_lbl} job ({job_id}) is still running in phase"
          f" {cur_phase!r} ({elapsed_s:.1f}s elapsed).{ccx_clause} Poll"
          f" `{poll_prefix}job_id={job_id!r}, sync_wait_s=15)`"
          " without re-submitting (holds up to 15s per poll), or pass"
          f" `cancel_job_id={job_id!r}` to abort {abort_target}.{budget_note}"
      )
    out: dict[str, Any] = {
        "status": "in_progress",
        "ok": True,
        "tool": tool_lbl,
        "job_id": job_id,
        "engine": engine_lbl,
        "phase": cur_phase,
        "driver_timings_s": phase_snap.get("driver_timings_s", {}),
        "elapsed_s": elapsed_s,
        "remaining_s": remaining_s,
        "sync_wait_s": round(max(0.0, reported_wait_s), 2),
        "timeout_s": eff_timeout_s,
        "poll_after_s": 3.0,
        "liveness": liveness_snap,
        "process_working": proc_working,
        "remediation": remediation_txt,
    }
    if timeout_extended:
      out["timeout_extended"] = True
    if ccx_progress:
      out["calculix_progress"] = ccx_progress
    if phase_snap.get("partial_step_path"):
      out["partial_step_path"] = phase_snap["partial_step_path"]
      out["partial_step_bytes"] = phase_snap["partial_step_bytes"]
    return out

  def _format_already_reported_async_poll(
      self,
      clean_id: str,
      prior_payload: Mapping[str, Any],
      *,
      eff_tool: str,
      label_txt: str,
      engine: str,
  ) -> dict[str, Any]:
    """Formats a non-error response for repeat polls of an ended failed job."""
    prior_st = str(prior_payload.get("status") or "error").strip().lower()
    prior_err = str(prior_payload.get("error") or "").strip()
    out: dict[str, Any] = {
        "status": "job_already_ended",
        "ok": True,
        "already_reported": True,
        "async_completed": True,
        "tool": eff_tool,
        "job_id": clean_id,
        "engine": engine or "auto",
        "prior_status": prior_st or "error",
        "prior_timed_out": bool(prior_payload.get("timed_out")),
        "message": (
            f"{label_txt} job {clean_id!r} already ended and its terminal"
            f" failure (status={prior_st or 'error'}) was already reported."
            " Stop polling this `job_id`."
        ),
        "remediation": (
            f"Stop polling `job_id={clean_id!r}` -- the job has already ended."
            " Review `prior_error`, adjust your script or parameters, and"
            f" submit a fresh `{eff_tool}` call if needed."
        ),
    }
    if prior_err:
      out["prior_error"] = prior_err[:400]
    if prior_payload.get("timed_out_phase"):
      out["timed_out_phase"] = prior_payload["timed_out_phase"]
    return out

  def _deliver_completed_async_poll(
      self,
      clean_id: str,
      raw_payload: Mapping[str, Any],
      *,
      entry: dict[str, Any] | None,
      eff_tool: str,
      label_txt: str,
      default_engine: str,
  ) -> dict[str, Any]:
    """Returns a completed poll result, deduplicating repeat terminal errors."""
    raw_st = str(raw_payload.get("status") or "").strip().lower()
    raw_ok = raw_payload.get("ok")
    is_non_error_cancel = raw_st in ("cancelled", "canceled") and raw_ok is True
    is_terminal_failure = (
        raw_st not in ("ok", "success") and not is_non_error_cancel
    ) or (isinstance(raw_ok, bool) and not raw_ok)
    if is_terminal_failure:
      with self._cq_jobs_lock:
        already_reported = clean_id in self._reported_failed_job_ids or (
            entry is not None and bool(entry.get("terminal_error_reported"))
        )
        if not already_reported:
          self._reported_failed_job_ids[clean_id] = None
          while (
              len(self._reported_failed_job_ids) > _MAX_REPORTED_FAILED_JOB_IDS
          ):
            self._reported_failed_job_ids.popitem(last=False)
          if entry is not None:
            entry["terminal_error_reported"] = True
      if already_reported:
        return self._format_already_reported_async_poll(
            clean_id,
            raw_payload,
            eff_tool=eff_tool,
            label_txt=label_txt,
            engine=str(raw_payload.get("engine") or default_engine or "auto"),
        )
    out = dict(raw_payload)
    out.setdefault("job_id", clean_id)
    out.setdefault("async_completed", True)
    return out

  def _poll_cadquery_async_job(
      self,
      job_id: str,
      tool_name: str = "cadquery_or_build123d_execute",
      wait_s: float | None = None,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Polls an async open-source CAD job, optionally waiting or extending timeout."""
    clean_id = str(job_id or "").strip()
    err_prefix, label_txt, _ = _async_tool_meta(tool_name)
    with self._cq_jobs_lock:
      entry = self._cq_async_jobs.get(clean_id)
    if entry is None:
      disk_manifest, disk_result = self._load_os_async_job_disk(clean_id)
      if disk_result is not None:
        eff_tool = str(disk_result.get("tool") or tool_name)
        _, eff_label, _ = _async_tool_meta(eff_tool)
        return self._deliver_completed_async_poll(
            clean_id,
            disk_result,
            entry=None,
            eff_tool=eff_tool,
            label_txt=eff_label,
            default_engine=str(disk_result.get("engine") or "auto"),
        )
      if disk_manifest is not None:
        eff_tool = str(disk_manifest.get("tool") or tool_name)
        eff_prefix, eff_label, _ = _async_tool_meta(eff_tool)
        phase_snap = self._read_cadquery_phase_snapshot(
            str(disk_manifest.get("phase_json_path") or ""),
            step_path=str(disk_manifest.get("step_path") or ""),
            run_start_ts=float(disk_manifest.get("run_start_ts") or 0.0),
        )
        interrupted_out: dict[str, Any] = {
            "status": "error",
            "ok": False,
            "tool": eff_tool,
            "error_code": f"{eff_prefix}_job_interrupted",
            "job_id": clean_id,
            "phase": str(
                disk_manifest.get("phase")
                or phase_snap.get("phase")
                or "running"
            ),
            "driver_timings_s": phase_snap.get("driver_timings_s", {}),
            "error": (
                f"{eff_label} async job {clean_id!r} was interrupted when the"
                " GemCAD MCP worker restarted before completion."
            ),
            "remediation": (
                f"Re-run `{eff_tool}` once with your input; partial output"
                " (if any) is noted in `phase`."
            ),
        }
        if eff_tool == "calculix_gmsh_run_fea":
          ccx_prog = _read_calculix_progress_snapshot(
              sta_path=str(disk_manifest.get("sta_path") or ""),
              dat_path=str(disk_manifest.get("dat_path") or ""),
          )
          if ccx_prog:
            interrupted_out["calculix_progress"] = ccx_prog
        return interrupted_out
      return {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": f"{err_prefix}_job_not_found",
          "job_id": clean_id,
          "error": (
              f"{label_txt} async job {clean_id!r} was not found"
              " (session restarted or job history evicted)."
          ),
      }
    done_ev = entry.get("done_event")
    timeout_extended = False
    if (
        isinstance(done_ev, threading.Event)
        and not done_ev.is_set()
        and timeout_s is not None
    ):
      req_to = _normalize_optional_timeout(timeout_s)
      if req_to is not None:
        req_to = min(float(MAX_CADQUERY_POLL_TIMEOUT_EXTENSION_S), req_to)
        manifest_to_persist: dict[str, Any] | None = None
        with self._cq_jobs_lock:
          cur_to = float(entry.get("timeout_s") or 0.0)
          started_m = float(
              entry.get("started_mono") or _unbiased_working_clock_s()
          )
          cur_dl = float(entry.get("deadline_mono") or (started_m + cur_to))
          meta_ref = entry.get("progress_meta")
          raw_live = (
              meta_ref.get("liveness")
              if isinstance(meta_ref, Mapping)
              else None
          )
          live_state = (
              str(raw_live.get("state") or "")
              if isinstance(raw_live, Mapping)
              else ""
          )
          if req_to > cur_to and live_state != "idle_stalled":
            new_dl = max(cur_dl, started_m + req_to)
            entry["timeout_s"] = req_to
            entry["deadline_mono"] = new_dl
            if isinstance(meta_ref, dict):
              meta_ref["timeout_s"] = req_to
              meta_ref["deadline_mono"] = new_dl
            timeout_extended = True
            meta_dict = meta_ref if isinstance(meta_ref, Mapping) else {}
            manifest_to_persist = {
                "job_id": clean_id,
                "tool": str(entry.get("tool") or tool_name),
                "engine": str(
                    meta_dict.get("engine") or entry.get("engine") or "auto"
                ),
                "scratch_dir": self.scratch_dir,
                "started_epoch": (
                    time.time()
                    - max(0.0, _unbiased_working_clock_s() - started_m)
                ),
                "sync_wait_s": float(entry.get("sync_wait_s") or 0.0),
                "timeout_s": req_to,
                "phase_json_path": str(meta_dict.get("phase_json_path") or ""),
                "step_path": str(meta_dict.get("step_path") or ""),
                "run_start_ts": float(meta_dict.get("run_start_ts") or 0.0),
            }
            for extra_k in (
                "phase",
                "sta_path",
                "dat_path",
                "frd_path",
                "inp_path",
            ):
              if meta_dict.get(extra_k):
                manifest_to_persist[extra_k] = str(meta_dict[extra_k])
        if manifest_to_persist is not None:
          self._persist_os_async_job_json(
              clean_id, ".json", manifest_to_persist
          )
    poll_wait = 0.0
    if (
        isinstance(done_ev, threading.Event)
        and not done_ev.is_set()
        and wait_s is not None
    ):
      try:
        poll_wait = min(15.0, max(0.0, float(wait_s)))
      except (TypeError, ValueError):
        poll_wait = 0.0
      if poll_wait > 0.0:
        poll_deadline = _unbiased_working_clock_s() + poll_wait
        outer_cancel_ev = get_active_cancel_event()
        while not done_ev.is_set():
          rem = poll_deadline - _unbiased_working_clock_s()
          if rem <= 0.0:
            break
          if outer_cancel_ev is not None and outer_cancel_ev.is_set():
            break
          done_ev.wait(timeout=min(rem, 0.25))
    if isinstance(done_ev, threading.Event) and done_ev.is_set():
      res_box = entry.get("result_box")
      eff_tool = str(entry.get("tool") or tool_name)
      eff_engine = str(entry.get("engine") or "auto")
      payload_snap: dict[str, Any] | None = None
      err_snap = ""
      with self._cq_jobs_lock:
        if isinstance(res_box, Mapping):
          raw_p = res_box.get("payload")
          if isinstance(raw_p, dict):
            payload_snap = dict(raw_p)
          err_snap = str(res_box.get("error") or "")
      if payload_snap is not None:
        return self._deliver_completed_async_poll(
            clean_id,
            payload_snap,
            entry=entry,
            eff_tool=eff_tool,
            label_txt=label_txt,
            default_engine=eff_engine,
        )
      fallback_err = {
          "status": "error",
          "ok": False,
          "tool": eff_tool,
          "job_id": clean_id,
          "engine": eff_engine,
          "error": err_snap or "Background execution failed.",
      }
      return self._deliver_completed_async_poll(
          clean_id,
          fallback_err,
          entry=entry,
          eff_tool=eff_tool,
          label_txt=label_txt,
          default_engine=eff_engine,
      )
    return self._build_cadquery_in_progress_payload(
        clean_id, entry, wait_s=poll_wait, timeout_extended=timeout_extended
    )

  def _format_completed_async_cancel(
      self,
      clean_id: str,
      prior_payload: Mapping[str, Any] | None,
      *,
      eff_tool: str,
      eff_label: str,
      engine: str,
      phase: str,
      elapsed_s: float | None = None,
      prior_err: str = "",
  ) -> dict[str, Any]:
    """Formats a non-error response when cancelling an already-ended job."""
    if prior_payload is not None:
      prior_st = str(prior_payload.get("status") or "").strip().lower()
      prior_ok = prior_payload.get("ok")
      prior_failed_ok = isinstance(prior_ok, bool) and not prior_ok
      if prior_st == "ok" and not prior_failed_ok:
        out = dict(prior_payload)
        out.setdefault("job_id", clean_id)
        out["already_completed"] = True
        return out
      if prior_st in ("cancelled", "canceled"):
        out = dict(prior_payload)
        out.pop("error", None)
        out.pop("timed_out", None)
        out.pop("error_code", None)
        out["status"] = "cancelled"
        out["ok"] = True
        out["cancelled"] = True
        out["already_completed"] = True
        out.setdefault("stopped", False)
        out.setdefault("job_id", clean_id)
        return out
      eff_prior_err = str(prior_payload.get("error") or prior_err).strip()
    else:
      prior_st = "error"
      eff_prior_err = str(prior_err or "").strip()

    cancelled_done: dict[str, Any] = {
        "status": "cancelled",
        "ok": True,
        "cancelled": True,
        "already_completed": True,
        "stopped": False,
        "tool": eff_tool,
        "job_id": clean_id,
        "engine": engine or "auto",
        "phase": phase or "finished",
        "prior_status": prior_st or "error",
        "message": (
            f"{eff_label} job {clean_id!r} had already ended"
            f" (status={prior_st or 'error'}) before cancellation arrived;"
            " no background process remains active."
        ),
    }
    if elapsed_s is not None:
      cancelled_done["elapsed_s"] = elapsed_s
    if eff_prior_err:
      cancelled_done["prior_error"] = eff_prior_err[:400]
    return cancelled_done

  def _cancel_cadquery_async_job(
      self, job_id: str, tool_name: str = "cadquery_or_build123d_execute"
  ) -> dict[str, Any]:
    """Cancels a running async open-source CAD job and reaps its subprocess."""
    clean_id = str(job_id or "").strip()
    err_prefix, label_txt, _ = _async_tool_meta(tool_name)
    with self._cq_jobs_lock:
      entry = self._cq_async_jobs.get(clean_id)
    if entry is None:
      disk_manifest, disk_result = self._load_os_async_job_disk(clean_id)
      if disk_result is not None:
        eff_tool = str(disk_result.get("tool") or tool_name)
        _, eff_label, _ = _async_tool_meta(eff_tool)
        return self._format_completed_async_cancel(
            clean_id,
            disk_result,
            eff_tool=eff_tool,
            eff_label=eff_label,
            engine=str(disk_result.get("engine") or "auto"),
            phase=str(disk_result.get("phase") or "finished"),
        )
      if disk_manifest is not None:
        eff_tool = str(disk_manifest.get("tool") or tool_name)
        _, eff_label, _ = _async_tool_meta(eff_tool)
        phase_snap = self._read_cadquery_phase_snapshot(
            str(disk_manifest.get("phase_json_path") or ""),
            step_path=str(disk_manifest.get("step_path") or ""),
            run_start_ts=float(disk_manifest.get("run_start_ts") or 0.0),
        )
        return self._format_completed_async_cancel(
            clean_id,
            {
                "status": "interrupted",
                "error": (
                    f"{eff_label} job {clean_id!r} was interrupted when the"
                    " worker restarted before cancellation arrived."
                ),
            },
            eff_tool=eff_tool,
            eff_label=eff_label,
            engine=str(disk_manifest.get("engine") or "auto"),
            phase=str(
                disk_manifest.get("phase")
                or phase_snap.get("phase")
                or "interrupted"
            ),
        )
      return {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": f"{err_prefix}_job_not_found",
          "job_id": clean_id,
          "error": (
              f"{label_txt} async job {clean_id!r} was not found for"
              " cancellation."
          ),
      }
    eff_tool = str(entry.get("tool") or tool_name)
    _, eff_label, _ = _async_tool_meta(eff_tool)
    progress_meta = entry.get("progress_meta")
    meta_dict = progress_meta if isinstance(progress_meta, Mapping) else {}
    done_ev = entry.get("done_event")
    if isinstance(done_ev, threading.Event) and done_ev.is_set():
      res_box = entry.get("result_box")
      prior_payload = None
      prior_err = ""
      with self._cq_jobs_lock:
        if isinstance(res_box, Mapping):
          raw_payload = res_box.get("payload")
          if isinstance(raw_payload, dict):
            prior_payload = dict(raw_payload)
          prior_err = str(res_box.get("error") or "").strip()
      phase_snap = self._read_cadquery_phase_snapshot(
          str(meta_dict.get("phase_json_path") or "")
      )
      now_cancel_m = _unbiased_working_clock_s()
      elapsed_s = round(
          max(
              0.0,
              now_cancel_m - float(entry.get("started_mono") or now_cancel_m),
          ),
          2,
      )
      return self._format_completed_async_cancel(
          clean_id,
          prior_payload,
          eff_tool=eff_tool,
          eff_label=eff_label,
          engine=str(meta_dict.get("engine") or entry.get("engine") or "auto"),
          phase=str(
              meta_dict.get("phase") or phase_snap.get("phase") or "finished"
          ),
          elapsed_s=elapsed_s,
          prior_err=prior_err,
      )
    cancel_ev = entry.get("cancel_event")
    if isinstance(cancel_ev, threading.Event):
      cancel_ev.set()
    worker_t = entry.get("thread")
    if isinstance(worker_t, threading.Thread) and worker_t.is_alive():
      worker_t.join(timeout=2.0)
    phase_snap = self._read_cadquery_phase_snapshot(
        str(meta_dict.get("phase_json_path") or "")
    )
    now_cancel_m = _unbiased_working_clock_s()
    elapsed_s = round(
        max(
            0.0,
            now_cancel_m - float(entry.get("started_mono") or now_cancel_m),
        ),
        2,
    )
    cancelled_payload: dict[str, Any] = {
        "status": "cancelled",
        "ok": True,
        "cancelled": True,
        "stopped": True,
        "tool": eff_tool,
        "job_id": clean_id,
        "engine": str(meta_dict.get("engine") or entry.get("engine") or "auto"),
        "phase": str(
            meta_dict.get("phase") or phase_snap.get("phase") or "running"
        ),
        "elapsed_s": elapsed_s,
        "message": (
            f"Cancelled {eff_label} job {clean_id!r} after {elapsed_s:.1f}s."
        ),
    }
    if eff_tool == "calculix_gmsh_run_fea":
      ccx_prog = _read_calculix_progress_snapshot(
          sta_path=str(meta_dict.get("sta_path") or ""),
          dat_path=str(meta_dict.get("dat_path") or ""),
          stdout_tail=str(meta_dict.get("stdout_tail") or ""),
      )
      if ccx_prog:
        cancelled_payload["calculix_progress"] = ccx_prog
    res_box = entry.get("result_box")
    with self._cq_jobs_lock:
      if isinstance(res_box, dict):
        res_box["cancelled_finalized"] = True
        res_box["payload"] = cancelled_payload
        res_box.pop("exception", None)
        res_box.pop("error", None)
      if isinstance(done_ev, threading.Event):
        done_ev.set()
      self._persist_os_async_job_json(
          clean_id, ".result.json", cancelled_payload
      )
    return cancelled_payload

  def _unavailable_response(
      self,
      tool_name: str,
      missing_capability: str,
      detail: str,
  ) -> dict[str, Any]:
    """Builds a strict real-kernel `capability_unavailable` payload."""
    install_script = _resolve_reported_install_script()
    install_cmd = build_install_remediation_command(self.backend)
    fallback_clause = f" (fallback: `{install_cmd}`)" if install_cmd else ""
    return {
        "status": "capability_unavailable",
        "tool": tool_name,
        "missing_capability": missing_capability,
        "strict_real_kernel": STRICT_REAL_SOLVE,
        "zero_license_required": True,
        "backend": self.backend,
        "install_script": install_script,
        "install_command": install_cmd,
        "error": (
            f"{detail} Call `gemcad_setup(adapter='opensource',"
            f" install_missing_packages=True, skip_apt=True)`{fallback_clause}"
            " to provision the real open-source kernel."
        ),
    }

  def _run_cmd(
      self,
      cmd: Sequence[str],
      *,
      cwd: str | None = None,
      env: Mapping[str, str] | None = None,
      timeout_s: float | None = None,
      cancel_event: threading.Event | None = None,
      liveness_sink: dict[str, Any] | None = None,
      idle_stall_timeout_s: float | None = None,
  ) -> subprocess.CompletedProcess[str]:
    """Executes a subprocess in an isolated process group, reaping on cancel, stall, or timeout."""
    eff_cancel = (
        cancel_event if cancel_event is not None else get_active_cancel_event()
    )
    if eff_cancel is not None and eff_cancel.is_set():
      raise SubprocessCancelledError(
          f"Cancelled before launching {list(cmd)[:2]!r}."
      )
    eff_timeout = _normalize_optional_timeout(timeout_s)
    eff_sink = (
        liveness_sink
        if liveness_sink is not None
        else get_active_liveness_sink()
    )
    eff_idle_stall_s: float | None = None
    if _process_liveness is not None and not self.xbox_exec_prefix:
      if idle_stall_timeout_s is not None:
        eff_idle_stall_s = _process_liveness.resolve_optional_stall_timeout(
            idle_stall_timeout_s,
            "GEMCAD_OPENSOURCE_IDLE_STALL_S",
            None,
            minimum_s=2.0,
        )
      elif _is_compiled_stall_watchdog_cmd(cmd):
        eff_idle_stall_s = _process_liveness.resolve_optional_stall_timeout(
            None,
            "GEMCAD_OPENSOURCE_IDLE_STALL_S",
            DEFAULT_OPENSOURCE_COMPILED_IDLE_STALL_S,
            minimum_s=2.0,
        )
    full_cmd = (
        [*self.xbox_exec_prefix, *cmd] if self.xbox_exec_prefix else list(cmd)
    )
    eff_env = _build_headless_cad_env(env)
    use_new_session = os.name != "nt"
    proc = subprocess.Popen(
        full_cmd,
        cwd=cwd or self.scratch_dir,
        env=eff_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_windows_no_window_creationflags(),
        start_new_session=use_new_session,
    )
    use_monitored_wait = (
        _process_liveness is not None
        and (eff_sink is not None or eff_idle_stall_s is not None)
        and isinstance(getattr(proc, "pid", None), int)
        and int(getattr(proc, "pid", 0) or 0) > 0
        and hasattr(proc, "poll")
    )
    if not use_monitored_wait:
      done_evt = threading.Event()
      cancelled_evt = threading.Event()
      watcher: threading.Thread | None = None
      if eff_cancel is not None:

        def _watch_cancel() -> None:
          while not done_evt.is_set():
            if eff_cancel.wait(timeout=0.25):
              cancelled_evt.set()
              _reap_proc_group(proc, use_new_session)
              return

        watcher = threading.Thread(target=_watch_cancel, daemon=True)
        watcher.start()

      try:
        stdout_str, stderr_str = proc.communicate(timeout=eff_timeout)
      except subprocess.TimeoutExpired:
        done_evt.set()
        _reap_proc_group(proc, use_new_session)
        try:
          stdout_str, stderr_str = proc.communicate(timeout=5.0)
        except subprocess.TimeoutExpired:
          for pipe_name in ("stdout", "stderr"):
            pipe = getattr(proc, pipe_name, None)
            reader_thread = getattr(proc, f"{pipe_name}_thread", None)
            if pipe is not None and (
                reader_thread is None or not reader_thread.is_alive()
            ):
              try:
                pipe.close()
              except OSError:
                # Best-effort close when an orphaned grandchild holds pipe ends.
                pass
          stdout_str, stderr_str = "", ""
        if cancelled_evt.is_set():
          raise SubprocessCancelledError(
              f"Cancelled execution of {full_cmd[:2]!r}."
          ) from None
        raise subprocess.TimeoutExpired(
            full_cmd, eff_timeout or 0.0, output=stdout_str, stderr=stderr_str
        ) from None
      except BaseException:
        done_evt.set()
        _reap_proc_group(proc, use_new_session)
        try:
          proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
          # Avoid blocking cancel forever if a grandchild holds the handle.
          pass
        raise
      finally:
        done_evt.set()
        if watcher is not None:
          watcher.join(timeout=1.0)
      if cancelled_evt.is_set():
        raise SubprocessCancelledError(
            f"Cancelled execution of {full_cmd[:2]!r}."
        )
      if use_new_session and hasattr(os, "killpg"):
        try:
          os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
          pass
      return subprocess.CompletedProcess(
          args=full_cmd,
          returncode=int(proc.returncode or 0),
          stdout=stdout_str,
          stderr=stderr_str,
      )

    # Monitored path: drains pipes on daemon threads and tracks process-tree
    # CPU, I/O, RSS, child PIDs, and output/artifact growth every 1.0s.
    out_chunks: list[str] = []
    err_chunks: list[str] = []
    out_lock = threading.Lock()
    out_bytes_box = [0]
    err_bytes_box = [0]
    t_out = threading.Thread(
        target=_drain_text_stream_bounded,
        args=(proc.stdout, out_chunks, out_bytes_box, out_lock),
        daemon=True,
    )
    t_err = threading.Thread(
        target=_drain_text_stream_bounded,
        args=(proc.stderr, err_chunks, err_bytes_box, out_lock),
        daemon=True,
    )
    t_out.start()
    t_err.start()

    def _collect_streams(join_timeout: float = 2.0) -> tuple[str, str]:
      t_out.join(timeout=join_timeout)
      t_err.join(timeout=join_timeout)
      for pipe, thr in ((proc.stdout, t_out), (proc.stderr, t_err)):
        if pipe is not None and not thr.is_alive():
          try:
            pipe.close()
          except OSError:
            pass
      with out_lock:
        return "".join(out_chunks), "".join(err_chunks)

    exe_label = (
        os.path.basename(str(cmd[0] or "subprocess")) if cmd else "subprocess"
    )
    t0_m = _unbiased_working_clock_s()
    prev_wall_t, prev_work_t = time.time(), t0_m
    mon = _process_liveness.ProcessTreeActivityMonitor(
        engine=exe_label,
        root_pid=int(proc.pid),
        idle_stall_timeout_s=eff_idle_stall_s,
    )
    deadline = (t0_m + eff_timeout) if eff_timeout is not None else None
    hard_active_deadline: float | None = None
    if (
        eff_timeout
        and eff_timeout >= 60.0
        and exe_label.lower().startswith(("ccx", "calculix"))
    ):
      hard_active_deadline = t0_m + max(eff_timeout * 2.0, 600.0)
    sink_base_dl: float | None = None
    if isinstance(eff_sink, Mapping):
      raw_base_dl = eff_sink.get("deadline_mono")
      if isinstance(raw_base_dl, (int, float)) and math.isfinite(
          float(raw_base_dl)
      ):
        sink_base_dl = float(raw_base_dl)
    # Only allow live poll deadline extensions to raise this subprocess's
    # deadline when it runs against the outer job budget (never inflate shorter
    # internal helpers like `_probe_python_modules(..., timeout_s=30.0)`).
    can_follow_sink_extension = deadline is not None and (
        sink_base_dl is None or deadline >= (sink_base_dl - 2.0)
    )
    last_sample_m = t0_m
    if eff_sink is not None:
      eff_sink.pop("stdout_tail", None)
      eff_sink["liveness"] = mon.record_sample(
          _process_liveness.sample_process_tree_activity(int(proc.pid)),
          output_bytes=0,
      )
    stall_exc: SubprocessStalledError | None = None
    timed_out = False
    cancelled = False

    try:
      while True:
        if proc.poll() is not None:
          break
        if eff_cancel is not None and eff_cancel.is_set():
          cancelled = True
          break
        if (
            can_follow_sink_extension
            and isinstance(eff_sink, Mapping)
            and deadline is not None
        ):
          ext_dl = eff_sink.get("deadline_mono")
          if (
              isinstance(ext_dl, (int, float))
              and math.isfinite(float(ext_dl))
              and float(ext_dl) > deadline
              and (sink_base_dl is None or float(ext_dl) > sink_base_dl)
          ):
            deadline = float(ext_dl)
            ext_to = eff_sink.get("timeout_s")
            if (
                isinstance(ext_to, (int, float))
                and math.isfinite(float(ext_to))
                and float(ext_to) > float(eff_timeout or 0.0)
            ):
              eff_timeout = float(ext_to)
        now_m, now_wall_t = _unbiased_working_clock_s(), time.time()
        sleep_gap_s = (now_wall_t - prev_wall_t) - max(0.0, now_m - prev_work_t)
        prev_wall_t, prev_work_t = now_wall_t, now_m
        if sleep_gap_s >= 15.0:
          std_logging.info("Sleep/wake %s (~%.1fs).", exe_label, sleep_gap_s)
          wake_fn = getattr(mon, "record_sleep_wake", None)
          if callable(wake_fn):
            wake_fn(sleep_gap_s=sleep_gap_s, now_mono=now_m)
          else:
            mon._last_active_mono = now_m  # pylint: disable=protected-access
          last_sample_m = now_m
        if deadline is not None and now_m >= deadline:
          snap = getattr(mon, "last_snapshot", None)
          is_active = (
              isinstance(snap, Mapping)
              and snap.get("state") == "computing"
              and snap.get("process_working")
              and not snap.get("stall_reason")
              and float(snap.get("idle_streak_s") or 0.0) < 30.0
          )
          if (
              hard_active_deadline
              and now_m < hard_active_deadline
              and is_active
          ):
            deadline = min(hard_active_deadline, now_m + 60.0)
            eff_timeout = max(float(eff_timeout or 0.0), deadline - t0_m)
            std_logging.info("Extending %s to %.1fs.", exe_label, eff_timeout)
            continue
          timed_out = True
          break
        if (now_m - last_sample_m) >= 1.0:
          last_sample_m = now_m
          with out_lock:
            stream_out_bytes = out_bytes_box[0]
            stream_err_bytes = err_bytes_box[0]
            out_tail_txt = _tail_text_chunks(out_chunks, max_chars=8192)
            err_tail_txt = _tail_text_chunks(err_chunks, max_chars=8192)
          cur_out_bytes = stream_out_bytes + stream_err_bytes
          extra_mtime = 0.0
          if isinstance(eff_sink, Mapping):
            for p_key in (
                "phase_json_path",
                "step_path",
                "sta_path",
                "dat_path",
                "frd_path",
            ):
              p_val = str(eff_sink.get(p_key) or "")
              if p_val and os.path.isfile(p_val):
                try:
                  st = os.stat(p_val)
                  cur_out_bytes += int(st.st_size)
                  if st.st_mtime > extra_mtime:
                    extra_mtime = float(st.st_mtime)
                except OSError:
                  pass
          snap = mon.record_sample(
              _process_liveness.sample_process_tree_activity(int(proc.pid)),
              output_bytes=cur_out_bytes,
              extra_activity_mtime=extra_mtime,
              output_tail=(out_tail_txt, err_tail_txt),
              output_stream_bytes=(stream_out_bytes, stream_err_bytes),
          )
          if eff_sink is not None:
            eff_sink["liveness"] = snap
            if out_tail_txt:
              eff_sink["stdout_tail"] = out_tail_txt[-2048:]
          if snap.get("stall_reason"):
            _reap_proc_group(proc, use_new_session)
            try:
              proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
              pass
            so, se = _collect_streams(join_timeout=1.5)
            stall_code = (
                "opensource_output_spin_stall"
                if snap["stall_reason"] == "repeating_output_spin"
                else "opensource_idle_stall_timeout"
            )
            stall_exc = SubprocessStalledError(
                str(snap.get("stall_message") or snap["stall_reason"]),
                error_code=stall_code,
                reason=str(snap["stall_reason"]),
                liveness=snap,
                stdout=so,
                stderr=se,
            )
            break
        sleep_s = (
            0.2
            if deadline is None
            else min(0.2, max(0.02, deadline - _unbiased_working_clock_s()))
        )
        if eff_cancel is not None:
          if eff_cancel.wait(timeout=sleep_s):
            cancelled = True
            break
        else:
          time.sleep(sleep_s)
    except BaseException:
      if proc.poll() is None:
        _reap_proc_group(proc, use_new_session)
        try:
          proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
          pass
      raise

    if stall_exc is not None:
      raise stall_exc
    if cancelled:
      _reap_proc_group(proc, use_new_session)
      try:
        proc.wait(timeout=3.0)
      except subprocess.TimeoutExpired:
        pass
      _collect_streams(join_timeout=1.0)
      raise SubprocessCancelledError(
          f"Cancelled execution of {full_cmd[:2]!r}."
      )
    if timed_out:
      _reap_proc_group(proc, use_new_session)
      try:
        proc.wait(timeout=3.0)
      except subprocess.TimeoutExpired:
        pass
      so, se = _collect_streams(join_timeout=1.5)
      raise subprocess.TimeoutExpired(
          full_cmd, eff_timeout or 0.0, output=so, stderr=se
      )
    so, se = _collect_streams(join_timeout=2.0)
    if use_new_session and hasattr(os, "killpg"):
      try:
        os.killpg(proc.pid, signal.SIGKILL)
      except OSError:
        pass
    return subprocess.CompletedProcess(
        args=full_cmd,
        returncode=int(proc.returncode or 0),
        stdout=so,
        stderr=se,
    )

  def run_cmd_checked(
      self,
      cmd: Sequence[str],
      *,
      tool_name: str,
      cwd: str | None = None,
      env: Mapping[str, str] | None = None,
      timeout_s: float | None = None,
      stage: str = "",
      remediation: str = "",
      cancel_event: threading.Event | None = None,
      idle_stall_timeout_s: float | None = None,
  ) -> tuple[subprocess.CompletedProcess[str] | None, dict[str, Any] | None]:
    """Runs `_run_cmd` and converts timeout/cancellation into structured JSON."""
    eff_cancel = (
        cancel_event if cancel_event is not None else get_active_cancel_event()
    )
    if eff_cancel is not None and eff_cancel.is_set():
      cancel_payload: dict[str, Any] = {
          "status": "cancelled",
          "tool": tool_name,
          "cancelled": True,
          "error": f"{tool_name} cancelled by client request.",
      }
      if stage:
        cancel_payload["stage"] = stage
      return None, cancel_payload

    if tool_name == "ngspice_run_simulation":
      default_watchdog_s = DEFAULT_NGSPICE_WATCHDOG_S
    elif tool_name == "cadquery_or_build123d_execute":
      default_watchdog_s = DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S
    else:
      default_watchdog_s = DEFAULT_TOOL_WATCHDOG_S
    eff_timeout = _resolve_tool_watchdog(timeout_s, default_watchdog_s)
    prev_cancel: threading.Event | None = None
    rebound = cancel_event is not None
    if rebound:
      prev_cancel = set_active_cancel_event(cancel_event)
    eff_idle_stall = idle_stall_timeout_s
    if eff_idle_stall is None:
      tool_default_idle_stall: float | None = None
      if tool_name == "blender_studio_render":
        tool_default_idle_stall = 90.0
      elif tool_name == "calculix_gmsh_run_fea":
        tool_default_idle_stall = 120.0
      elif tool_name == "cots_search_and_fetch_part":
        tool_default_idle_stall = 60.0
      if tool_default_idle_stall is not None:
        if _process_liveness is not None:
          eff_idle_stall = _process_liveness.resolve_optional_stall_timeout(
              None,
              "GEMCAD_OPENSOURCE_IDLE_STALL_S",
              tool_default_idle_stall,
              minimum_s=2.0,
          )
        else:
          eff_idle_stall = tool_default_idle_stall
    try:
      run_kwargs: dict[str, Any] = {
          "cwd": cwd,
          "env": env,
          "timeout_s": eff_timeout,
      }
      if eff_idle_stall is not None:
        run_kwargs["idle_stall_timeout_s"] = eff_idle_stall
      proc = self._run_cmd(cmd, **run_kwargs)
      return proc, None
    except SubprocessCancelledError as exc:
      payload_c: dict[str, Any] = {
          "status": "cancelled",
          "tool": tool_name,
          "cancelled": True,
          "error": str(exc) or f"{tool_name} cancelled.",
      }
      if stage:
        payload_c["stage"] = stage
      return None, payload_c
    except SubprocessStalledError as exc:
      payload_s: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "tool": tool_name,
          "error_code": exc.error_code,
          "stall_detected": True,
          "liveness": exc.liveness,
          "stdout": _strip_vtk_noise_lines(exc.stdout)[-2000:],
          "stderr": exc.stderr[-2000:],
          "error": str(exc),
      }
      if stage:
        payload_s["stage"] = stage
      if remediation:
        payload_s["remediation"] = remediation
      else:
        payload_s["remediation"] = (
            f"{tool_name} process tree stalled with zero CPU/I/O/output"
            " progress and was terminated early. Inspect input geometry,"
            " mesh/solver settings, or interactive prompts and retry."
        )
      return None, payload_s
    except subprocess.TimeoutExpired as exc:
      raw_out = exc.output
      raw_err = exc.stderr
      out_s = (
          raw_out.decode("utf-8", errors="replace")
          if isinstance(raw_out, (bytes, bytearray))
          else str(raw_out or "")
      )
      err_s = (
          raw_err.decode("utf-8", errors="replace")
          if isinstance(raw_err, (bytes, bytearray))
          else str(raw_err or "")
      )
      reported_to = round(
          max(float(eff_timeout or 0.0), float(exc.timeout or 0.0)), 2
      )
      payload: dict[str, Any] = {
          "status": "error",
          "tool": tool_name,
          "timed_out": True,
          "timeout_s": reported_to,
          "stdout": _strip_vtk_noise_lines(out_s)[-2000:],
          "stderr": err_s[-2000:],
          "error": (
              f"{tool_name} timed out after {round(reported_to, 1)}s"
              + (f" during stage {stage!r}." if stage else ".")
          ),
      }
      if stage:
        payload["stage"] = stage
      if remediation:
        payload["remediation"] = remediation
      return None, payload
    finally:
      if rebound:
        set_active_cancel_event(prev_cancel)

  def _probe_python_modules(
      self,
      python_bin: str,
      module_names: Sequence[str],
  ) -> dict[str, dict[str, Any]]:
    """Fast-probes availability and version of Python CAD/CAE modules in `python_bin`."""
    with self._state_lock:
      uncached = [
          m
          for m in module_names
          if (python_bin, m) not in self._module_probe_cache
      ]
    if uncached:
      probe_code = (
          "import importlib.metadata as md, importlib.util as iu,"
          " json\ndist_map = {'OCP': 'cadquery-ocp', 'OCC': 'pythonocc-core',"
          f" 'PIL': 'pillow'}}\nmods = {uncached!r}\nout = {{}}\nfor m in"
          " mods:\n  try:\n    spec = iu.find_spec(m)\n  except Exception:\n  "
          "  spec = None\n  if spec is None:\n    out[m] = {'installed':"
          " False}\n    continue\n  ver = ''\n  for dname in (dist_map.get(m,"
          " m), m.lower(), m.replace('_', '-')):\n    try:\n      ver ="
          " md.version(dname)\n      if ver:\n        break\n    except"
          " Exception:\n      pass\n  out[m] = {'installed': True, 'version':"
          " str(ver)}\nprint(json.dumps(out))\n"
      )
      probed_now: dict[str, dict[str, Any]] = {}
      try:
        proc = self._run_cmd([python_bin, "-c", probe_code], timeout_s=30.0)
        if proc.returncode == 0 and proc.stdout.strip():
          last_line = proc.stdout.strip().splitlines()[-1]
          parsed = json.loads(last_line)
          if isinstance(parsed, dict):
            probed_now = parsed
      except (
          OSError,
          subprocess.SubprocessError,
          SubprocessStalledError,
          ValueError,
      ):
        probed_now = {}
      if probed_now:
        with self._state_lock:
          for mod_name in uncached:
            self._module_probe_cache[(python_bin, mod_name)] = probed_now.get(
                mod_name, {"installed": False}
            )
    with self._state_lock:
      return {
          mod_name: dict(
              self._module_probe_cache.get(
                  (python_bin, mod_name), {"installed": False}
              )
          )
          for mod_name in module_names
      }

  def _find_python_with_module(self, module_name: str) -> str:
    """Returns the first Python interpreter able to `import <module_name>`."""
    for py_bin in _discover_venv_python_candidates():
      probed = self._probe_python_modules(py_bin, [module_name])
      if probed.get(module_name, {}).get("installed"):
        return py_bin
    return ""

  def _probe_cli_version(
      self,
      binary_path: str,
      version_args: Sequence[str],
  ) -> str:
    """Queries `--version` / `-v` on a discovered CLI binary."""
    if not binary_path:
      return ""
    try:
      proc = self._run_cmd([binary_path, *version_args], timeout_s=10.0)
      combined = (proc.stdout + "\n" + proc.stderr).strip()
      for line in combined.splitlines():
        cleaned = line.strip().strip("*").strip()
        if cleaned:
          return cleaned[:160]
    except (OSError, subprocess.SubprocessError, SubprocessStalledError):
      return ""
    return ""

  @staticmethod
  def _binary_fingerprint(
      binary_path: str, *, include_venv_meta: bool = False
  ) -> str:
    """Returns a fast `(realpath, mtime_ns, size)` fingerprint for disk caching."""
    if not binary_path:
      return ""
    try:
      real_p = os.path.realpath(binary_path)
      st = os.stat(real_p)
      parts = [f"{real_p}|{st.st_mtime_ns}|{st.st_size}"]
      if include_venv_meta:
        venv_root = os.path.dirname(
            os.path.dirname(os.path.abspath(binary_path))
        )
        pyvenv_cfg = os.path.join(venv_root, "pyvenv.cfg")
        if os.path.isfile(pyvenv_cfg):
          try:
            cst = os.stat(pyvenv_cfg)
            parts.append(f"cfg:{cst.st_mtime_ns}:{cst.st_size}")
          except OSError:
            pass
          lib_dir = os.path.join(venv_root, "lib")
          if os.path.isdir(lib_dir):
            try:
              for entry in sorted(os.listdir(lib_dir)):
                sp = os.path.join(lib_dir, entry, "site-packages")
                if os.path.isdir(sp):
                  sp_st = os.stat(sp)
                  parts.append(f"sp:{entry}:{sp_st.st_mtime_ns}")
            except OSError:
              pass
          win_sp = os.path.join(venv_root, "Lib", "site-packages")
          if os.path.isdir(win_sp):
            try:
              wsp_st = os.stat(win_sp)
              parts.append(f"sp:Lib:{wsp_st.st_mtime_ns}")
            except OSError:
              # Skip site-packages mtime if the directory is unreadable/removed.
              pass
      return ";".join(parts)
    except OSError:
      return ""

  @staticmethod
  def _cached_audit_paths_valid(cached_payload: Mapping[str, Any]) -> bool:
    """Verifies cached Python, installer, and tool binaries still exist."""

    def _safe_isfile(path: str, *, require_exec: bool = False) -> bool:
      try:
        if not os.path.isfile(path):
          return False
        if require_exec and os.name != "nt" and not os.access(path, os.X_OK):
          return False
        return True
      except (OSError, ValueError):
        return False

    raw_cands = cached_payload.get("python_candidates")
    if isinstance(raw_cands, Sequence) and not isinstance(
        raw_cands, (str, bytes)
    ):
      for py_cand in raw_cands:
        py_s = str(py_cand or "").strip()
        if not py_s:
          continue
        if _is_windows_apps_stub(py_s):
          return False
        if not _safe_isfile(py_s, require_exec=True):
          return False
    install_cmd = str(cached_payload.get("install_command") or "").strip()
    install_script = str(cached_payload.get("install_script") or "").strip()
    if os.name == "nt":
      if (
          install_cmd.startswith(("bash ", "python ", "python3 "))
          or "%LOCALAPPDATA%" in install_cmd
          or " && " in install_cmd
      ):
        return False
    elif install_cmd.startswith("bash "):
      if not install_script or not _safe_isfile(install_script):
        return False
    caps = cached_payload.get("capabilities")
    if isinstance(caps, Mapping):
      for cap in caps.values():
        if not isinstance(cap, Mapping) or not cap.get("available"):
          continue
        cap_py = str(cap.get("python_executable") or "").strip()
        if cap_py and (
            _is_windows_apps_stub(cap_py) or not _safe_isfile(cap_py)
        ):
          return False
        cap_bin = str(cap.get("binary") or "").strip()
        if cap_bin and os.path.isabs(cap_bin) and not _safe_isfile(cap_bin):
          return False
    return True

  @staticmethod
  def _load_cli_audit_disk_cache() -> dict[str, Any]:
    """Loads persisted binary-fingerprint capability audit cache from disk."""
    cache_path = _resolve_cli_audit_cache_path()
    if not cache_path:
      return {}
    try:
      if os.path.isfile(cache_path):
        with open(cache_path, "r", encoding="utf-8") as fh:
          data = json.load(fh)
        if isinstance(data, dict):
          return data
    except (OSError, ValueError):
      pass
    return {}

  @staticmethod
  def _save_cli_audit_disk_cache(cache_data: dict[str, Any]) -> None:
    """Atomically saves binary-fingerprint capability audit cache to disk."""
    cache_path = _resolve_cli_audit_cache_path()
    if not cache_path:
      return
    tmp_path = f"{cache_path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
      cache_dir = os.path.dirname(cache_path)
      if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
      with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(cache_data, fh, sort_keys=True)
      os.replace(tmp_path, cache_path)
    except OSError:
      try:
        if os.path.isfile(tmp_path):
          os.unlink(tmp_path)
      except OSError:
        # Best-effort cleanup of temp cache file after a write/replace failure.
        pass

  def _probe_blender_capabilities(
      self,
      blender_bin: str,
      *,
      fast_check: bool = False,
  ) -> dict[str, Any]:
    """Probes real Blender version, supported render engines, and OIDN support."""
    if not blender_bin:
      return {
          "available": False,
          "binary": "",
          "abi_isolated_subprocess": True,
          "version": "",
          "render_engines": [],
          "denoisers": [],
          "openimagedenoise": False,
      }
    if fast_check:
      return {
          "available": True,
          "binary": blender_bin,
          "abi_isolated_subprocess": True,
          "version": "",
          "render_engines": [],
          "denoisers": [],
          "openimagedenoise": False,
          "probed_live_engines": False,
      }
    probe_expr = (
        "import bpy, json\nscn = bpy.context.scene\nengines = []\nfor eng in"
        " ('CYCLES', 'BLENDER_EEVEE', 'BLENDER_EEVEE_NEXT',"
        " 'BLENDER_WORKBENCH'):\n  try:\n    scn.render.engine = eng\n   "
        " engines.append(eng)\n  except Exception:\n    pass\ndenoisers ="
        " []\ntry:\n  if hasattr(scn, 'cycles') and 'denoiser' in"
        " scn.cycles.bl_rna.properties:\n    denoisers = [it.identifier for it"
        " in scn.cycles.bl_rna.properties['denoiser'].enum_items]\nexcept"
        " Exception:\n  denoisers = []\nprint('GEMCAD_BLENDER_CAP:' +"
        " json.dumps({\n  'version': 'Blender ' +"
        " str(bpy.app.version_string),\n  'render_engines': engines,\n "
        " 'denoisers': denoisers,\n  'openimagedenoise': 'OPENIMAGEDENOISE' in"
        " denoisers,\n}))\n"
    )
    try:
      proc = self._run_cmd(
          [blender_bin, "-b", "--factory-startup", "--python-expr", probe_expr],
          timeout_s=15.0,
      )
      combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
      for line in combined.splitlines():
        if "GEMCAD_BLENDER_CAP:" in line:
          payload_str = line.split("GEMCAD_BLENDER_CAP:", 1)[1].strip()
          parsed = json.loads(payload_str)
          if isinstance(parsed, dict):
            return {
                "available": True,
                "binary": blender_bin,
                "abi_isolated_subprocess": True,
                "version": str(parsed.get("version", "")),
                "render_engines": list(parsed.get("render_engines", [])),
                "denoisers": list(parsed.get("denoisers", [])),
                "openimagedenoise": bool(parsed.get("openimagedenoise", False)),
                "probed_live_engines": True,
            }
    except (
        OSError,
        subprocess.SubprocessError,
        SubprocessStalledError,
        ValueError,
    ):
      pass
    ver = self._probe_cli_version(blender_bin, ("--version",))
    return {
        "available": True,
        "binary": blender_bin,
        "abi_isolated_subprocess": True,
        "version": ver,
        "render_engines": [],
        "denoisers": [],
        "openimagedenoise": False,
        "probed_live_engines": False,
    }

  def os_cad_capabilities_audit(
      self,
      force_refresh: bool = False,
      fast_check: bool = False,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Audits local/container installation and versions of open-source CAD/ECAD/CAE kernels.

    Probes FreeCAD (`freecadcmd`/`FreeCAD`), CadQuery (`cadquery`), Build123d
    (`build123d`), OpenCASCADE (`OCP`/`OCC`), OpenSCAD (`openscad`), Gmsh
    (`gmsh`), CalculiX FEA (`ccx`), KiCad (`kicad-cli`/`pcbnew`), Ngspice
    (`ngspice`), Blender (`blender`), and Trimesh/Manifold3D
    (`trimesh`/`manifold3d`) concurrently with binary-fingerprint disk caching.

    Returns:
      Structured capability dictionary listing installed binaries, Python
      modules, versions, headless Xvfb availability, and installer remediation.
    """
    eff_fast = bool(fast_check or kwargs.get("quick", False))
    py_candidates = _discover_venv_python_candidates()
    cur_host = socket.gethostname()
    ext_mode = _is_external_mode()
    plugin_root_env = os.environ.get("PLUGIN_ROOT", "").strip()
    gemcad_plugin_root_env = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
    data_root = _resolve_gemcad_data_root()
    module_path = os.path.abspath(__file__) if __file__ else ""
    module_fp = self._binary_fingerprint(module_path)
    install_script_path = _resolve_reported_install_script()
    install_script_fp = self._binary_fingerprint(install_script_path)
    cache_key = (
        cur_host,
        os.name,
        sys.platform,
        self.backend,
        self.xbox_exec_prefix,
        tuple(py_candidates),
        eff_fast,
        ext_mode,
        plugin_root_env,
        gemcad_plugin_root_env,
        data_root,
        module_path,
        module_fp,
        install_script_path,
        install_script_fp,
        os.environ.get("GEMCAD_OS_VENV", ""),
        os.environ.get("GEMCAD_CAD_VENV", ""),
        os.environ.get("GEMCAD_OPENSOURCE_PYTHON", ""),
        os.environ.get("GEMCAD_CAD_VENV_PYTHON", ""),
        os.environ.get("GEMCAD_FREECAD_CMD", ""),
        os.environ.get("GEMCAD_OPENSCAD_BIN", ""),
        os.environ.get("GEMCAD_GMSH_BIN", ""),
        os.environ.get("GEMCAD_CCX_BIN", ""),
        os.environ.get("GEMCAD_KICAD_CLI", ""),
        os.environ.get("GEMCAD_KICAD_CLI_BIN", ""),
        os.environ.get("GEMCAD_NGSPICE_BIN", ""),
        os.environ.get("GEMCAD_BLENDER_BIN", ""),
    )
    if force_refresh:
      with self._state_lock:
        self._module_probe_cache.clear()
      with _CAPABILITIES_AUDIT_LOCK:
        _CAPABILITIES_AUDIT_CACHE.pop(cache_key, None)
    else:
      now_mono = time.monotonic()
      with _CAPABILITIES_AUDIT_LOCK:
        cached_item = _CAPABILITIES_AUDIT_CACHE.get(cache_key)
        if (
            cached_item is not None
            and (now_mono - cached_item[0]) < _CAPABILITIES_AUDIT_TTL_S
            and self._cached_audit_paths_valid(cached_item[1])
        ):
          cached_copy = copy.deepcopy(cached_item[1])
          cached_copy["scratch_dir"] = self.scratch_dir
          cached_copy["install_script"] = _resolve_reported_install_script()
          cached_copy["install_command"] = build_install_remediation_command(
              self.backend
          )
          cached_copy["cache_hit"] = True
          return cached_copy

    freecad_bin = _discover_isolated_freecad_binary()
    openscad_bin = _discover_openscad_binary()
    gmsh_bin = _discover_gmsh_binary()
    ccx_bin = _discover_ccx_binary()
    kicad_cli_bin = _discover_kicad_cli_binary()
    ngspice_bin = _discover_ngspice_binary()
    blender_bin = _discover_blender_binary()

    gl_backends = detect_headless_gl_backends()
    resolved_headless_env = resolve_headless_cad_env_defaults(gl_backends)

    # Check persistent binary-fingerprint disk cache for cold fresh processes
    # (local backend only; bypassed on force_refresh=True).
    use_disk_cache = (
        self.backend == "local"
        and not self.xbox_exec_prefix
        and not force_refresh
    )
    disk_fp_key = ""
    if self.backend == "local" and not self.xbox_exec_prefix:
      fp_payload = {
          "v": _CLI_AUDIT_DISK_CACHE_VERSION,
          "host": cur_host,
          "os_name": os.name,
          "platform": sys.platform,
          "plugin_root": plugin_root_env,
          "gemcad_plugin_root": gemcad_plugin_root_env,
          "data_root": data_root,
          "module_path": module_path,
          "module_fp": module_fp,
          "install_script_path": install_script_path,
          "install_script_fp": install_script_fp,
          "fast_check": eff_fast,
          "external_mode": ext_mode,
          "gl_backends": gl_backends,
          "py": [
              (p, self._binary_fingerprint(p, include_venv_meta=True))
              for p in py_candidates
          ],
          "bins": {
              "freecad": self._binary_fingerprint(freecad_bin),
              "openscad": self._binary_fingerprint(openscad_bin),
              "gmsh": self._binary_fingerprint(gmsh_bin),
              "ccx": self._binary_fingerprint(ccx_bin),
              "kicad_cli": self._binary_fingerprint(kicad_cli_bin),
              "ngspice": self._binary_fingerprint(ngspice_bin),
              "blender": self._binary_fingerprint(blender_bin),
          },
      }
      disk_fp_key = hashlib.sha256(
          json.dumps(fp_payload, sort_keys=True).encode("utf-8")
      ).hexdigest()
      if use_disk_cache:
        with _CAPABILITIES_AUDIT_LOCK:
          disk_cache = self._load_cli_audit_disk_cache()
        disk_hit = disk_cache.get(disk_fp_key)
        if (
            isinstance(disk_hit, dict)
            and isinstance(disk_hit.get("capabilities"), dict)
            and self._cached_audit_paths_valid(disk_hit)
        ):
          restored = copy.deepcopy(disk_hit)
          restored["scratch_dir"] = self.scratch_dir
          restored["install_script"] = _resolve_reported_install_script()
          restored["install_command"] = build_install_remediation_command(
              self.backend
          )
          restored["cache_hit"] = True
          restored["disk_cache_hit"] = True
          with _CAPABILITIES_AUDIT_LOCK:
            _CAPABILITIES_AUDIT_CACHE[cache_key] = (
                time.monotonic(),
                copy.deepcopy(restored),
            )
          return restored

    merged_py: dict[str, dict[str, Any]] = {}
    target_mods = (
        "FreeCAD",
        "Part",
        "cadquery",
        "build123d",
        "bd_warehouse",
        "OCP",
        "OCC",
        "mujoco",
        "coacd",
        "pcbnew",
        "kiutils",
        "skidl",
        "kinparse",
        "trimesh",
        "manifold3d",
        "pyvista",
        "ezdxf",
        "PIL",
        "matplotlib",
    )

    py_probe_tasks: list[tuple[str, tuple[str, ...]]] = []
    for py_bin in py_candidates:
      is_cad_venv = _is_gemcad_cad_venv_python(py_bin)
      mods_for_interp = (
          tuple(m for m in target_mods if m not in ("FreeCAD", "Part"))
          if is_cad_venv
          else target_mods
      )
      py_probe_tasks.append((py_bin, mods_for_interp))

    py_results_by_bin: dict[str, dict[str, dict[str, Any]]] = {}
    cli_versions: dict[str, str] = {}
    blender_cap: dict[str, Any] = {
        "available": False,
        "binary": "",
        "abi_isolated_subprocess": True,
        "version": "",
        "render_engines": [],
        "denoisers": [],
        "openimagedenoise": False,
    }

    cli_jobs: list[tuple[str, str, tuple[str, ...]]] = (
        []
        if eff_fast
        else [
            ("freecad", freecad_bin, ("--version",)),
            ("openscad", openscad_bin, ("--version",)),
            ("gmsh", gmsh_bin, ("--version",)),
            ("ccx", ccx_bin, ("-v",)),
            ("kicad", kicad_cli_bin, ("--version",)),
            ("ngspice", ngspice_bin, ("--version",)),
        ]
    )
    max_workers = max(1, min(12, len(py_probe_tasks) + len(cli_jobs) + 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
      py_futs = {
          pool.submit(self._probe_python_modules, py_bin, mods): py_bin
          for py_bin, mods in py_probe_tasks
      }
      cli_futs = {
          pool.submit(self._probe_cli_version, bin_path, ver_args): name
          for name, bin_path, ver_args in cli_jobs
          if bin_path
      }
      blender_fut = (
          pool.submit(
              self._probe_blender_capabilities,
              blender_bin,
              fast_check=eff_fast,
          )
          if blender_bin
          else None
      )

      for fut, py_bin in py_futs.items():
        try:
          py_results_by_bin[py_bin] = fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          py_results_by_bin[py_bin] = {}
      for fut, name in cli_futs.items():
        try:
          cli_versions[name] = fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          cli_versions[name] = ""
      if blender_fut is not None:
        try:
          blender_cap = blender_fut.result()
        except Exception:  # pylint: disable=broad-exception-caught
          blender_cap = {
              "available": True,
              "binary": blender_bin,
              "abi_isolated_subprocess": True,
              "version": "",
              "render_engines": [],
              "denoisers": [],
              "openimagedenoise": False,
          }

    # Merge Python probes in deterministic `py_candidates` priority order.
    for py_bin, _ in py_probe_tasks:
      res = py_results_by_bin.get(py_bin, {})
      for mod_name, info in res.items():
        if info.get("installed") and not merged_py.get(mod_name, {}).get(
            "installed"
        ):
          merged_py[mod_name] = {**info, "python_executable": py_bin}
        elif mod_name not in merged_py:
          merged_py[mod_name] = info

    kicad_ver = cli_versions.get("kicad", "") or merged_py.get(
        "pcbnew", {}
    ).get("version", "")
    kicad_major_match = re.search(r"(\d+)\.", kicad_ver)
    kicad_major = int(kicad_major_match.group(1)) if kicad_major_match else 0

    capabilities = {
        "freecad": {
            "available": bool(
                freecad_bin or merged_py.get("FreeCAD", {}).get("installed")
            ),
            "binary": freecad_bin,
            "abi_isolated_subprocess": True,
            "version": (
                cli_versions.get("freecad", "")
                or merged_py.get("FreeCAD", {}).get("version", "")
            ),
            "python_module": merged_py.get("FreeCAD", {}),
        },
        "cadquery": {
            "available": bool(merged_py.get("cadquery", {}).get("installed")),
            **merged_py.get("cadquery", {}),
        },
        "build123d": {
            "available": bool(merged_py.get("build123d", {}).get("installed")),
            "bd_warehouse": merged_py.get("bd_warehouse", {}),
            **merged_py.get("build123d", {}),
        },
        "opencascade": {
            "available": bool(
                merged_py.get("OCP", {}).get("installed")
                or merged_py.get("OCC", {}).get("installed")
                or merged_py.get("Part", {}).get("installed")
            ),
            "ocp": merged_py.get("OCP", {}),
            "ocp_required_pin": "<7.9.4 (7.9.3.1.1)",
            "pythonocc": merged_py.get("OCC", {}),
            "freecad_part": merged_py.get("Part", {}),
        },
        "openscad": {
            "available": bool(openscad_bin),
            "binary": openscad_bin,
            "version": cli_versions.get("openscad", ""),
        },
        "gmsh": {
            "available": bool(gmsh_bin),
            "binary": gmsh_bin,
            "abi_isolated_subprocess": True,
            "version": cli_versions.get("gmsh", ""),
        },
        "calculix_ccx": {
            "available": bool(ccx_bin),
            "binary": ccx_bin,
            "version": cli_versions.get("ccx", ""),
            "mujoco": merged_py.get("mujoco", {}),
            "coacd": merged_py.get("coacd", {}),
        },
        "kicad": {
            "available": bool(
                kicad_cli_bin
                or merged_py.get("pcbnew", {}).get("installed")
                or merged_py.get("kiutils", {}).get("installed")
            ),
            "kicad_cli": kicad_cli_bin,
            "version": kicad_ver,
            "allegro_brd_native_import": kicad_major >= 10,
            "pcbnew_python": merged_py.get("pcbnew", {}),
            "kiutils": merged_py.get("kiutils", {}),
            "skidl": merged_py.get("skidl", {}),
            "kinparse": merged_py.get("kinparse", {}),
        },
        "ngspice": {
            "available": bool(ngspice_bin),
            "binary": ngspice_bin,
            "version": cli_versions.get("ngspice", ""),
        },
        "trimesh_manifold3d": {
            "available": bool(
                merged_py.get("trimesh", {}).get("installed")
                or merged_py.get("manifold3d", {}).get("installed")
            ),
            "trimesh": merged_py.get("trimesh", {}),
            "manifold3d": merged_py.get("manifold3d", {}),
            "pyvista": merged_py.get("pyvista", {}),
            "ezdxf": merged_py.get("ezdxf", {}),
            "pillow": merged_py.get("PIL", {}),
            "matplotlib": merged_py.get("matplotlib", {}),
        },
        "blender": blender_cap,
    }

    available_kernels = sorted(
        k for k, v in capabilities.items() if v.get("available")
    )
    missing_kernels = sorted(
        k for k, v in capabilities.items() if not v.get("available")
    )
    default_py_exec = (
        py_candidates[0] if py_candidates else _default_python_fallback()
    )
    if os.name == "nt":
      cad_python_venv_order = [
          "GEMCAD_OPENSOURCE_PYTHON",
          "GEMCAD_CAD_VENV_PYTHON",
          "GEMCAD_OS_VENV",
          "GEMCAD_CAD_VENV",
          r"%GEMCAD_DATA_DIR%\venv\Scripts\python.exe",
          r"%LOCALAPPDATA%\gemcad\venv\Scripts\python.exe",
          r"~\.cache\gemcad\venv\Scripts\python.exe",
          r"~\.gemini\gemcad_cad_venv\Scripts\python.exe",
          r"C:\cad_pool\venv\Scripts\python.exe",
      ]
      isolated_subprocess_binaries = [
          "freecadcmd.exe",
          "kicad-cli.exe",
          "gmsh.exe",
          "ngspice_con.exe",
          "ccx.exe",
          "openscad.com",
          "blender.exe",
      ]
    else:
      cad_python_venv_order = [
          "GEMCAD_OPENSOURCE_PYTHON",
          "GEMCAD_CAD_VENV_PYTHON",
          "GEMCAD_OS_VENV",
          "GEMCAD_CAD_VENV",
          "${GEMCAD_DATA_DIR}/venv/bin/python",
          "~/.cache/gemcad/venv/bin/python",
          "~/.gemini/gemcad_cad_venv/bin/python",
          "/opt/cad-venv/bin/python",
      ]
      isolated_subprocess_binaries = [
          "freecadcmd",
          "/opt/FreeCAD/AppRun",
          "kicad-cli",
          "gmsh",
          "ngspice",
          "ccx",
          "openscad",
          "blender",
      ]
    result_payload: dict[str, Any] = {
        "status": "ok",
        "backend": self.backend,
        "platform": sys.platform,
        "zero_license_required": True,
        "strict_real_kernel": STRICT_REAL_SOLVE,
        "abi_isolation_policy": {
            "cad_python_venv_order": cad_python_venv_order,
            "isolated_subprocess_binaries": isolated_subprocess_binaries,
            "gdm_pinned_python_stack": dict(GDM_PINNED_PYTHON_STACK),
        },
        "scratch_dir": self.scratch_dir,
        "python_candidates": py_candidates,
        "python_executable": default_py_exec,
        "ready_count": len(available_kernels),
        "total_count": len(available_kernels) + len(missing_kernels),
        "headless_display": {
            "display_env": os.environ.get("DISPLAY", ""),
            "xvfb_run": (
                "" if os.name == "nt" else (safe_which("xvfb-run") or "")
            ),
            "gl_backends": gl_backends,
            "headless_env_defaults": resolved_headless_env,
            "recommended_python_invocation": (
                _format_recommended_python_invocation(default_py_exec)
            ),
        },
        "any_kernel_available": bool(available_kernels),
        "all_kernels_available": not missing_kernels,
        "available_kernels": available_kernels,
        "missing_kernels": missing_kernels,
        "capabilities": capabilities,
        "drawing_2d_export_ready": bool(
            merged_py.get("ezdxf", {}).get("installed")
            and merged_py.get("PIL", {}).get("installed")
            and merged_py.get("matplotlib", {}).get("installed")
        ),
        "install_script": install_script_path,
        "install_command": build_install_remediation_command(self.backend),
        "cache_hit": False,
        "disk_cache_hit": False,
    }
    with _CAPABILITIES_AUDIT_LOCK:
      _CAPABILITIES_AUDIT_CACHE[cache_key] = (
          time.monotonic(),
          copy.deepcopy(result_payload),
      )
      if disk_fp_key:
        disk_cache = self._load_cli_audit_disk_cache()
        disk_cache[disk_fp_key] = copy.deepcopy(result_payload)
        # Keep disk cache bounded to the most recent 16 environment entries.
        if len(disk_cache) > 16:
          for old_k in list(disk_cache.keys())[:-16]:
            disk_cache.pop(old_k, None)
        self._save_cli_audit_disk_cache(disk_cache)
    return result_payload

  def _audit_step_interference_via_ocp(
      self,
      step_path: str,
      *,
      enclosure_solid_indices: Sequence[int] | None = None,
      timeout_s: float | None = None,
  ) -> dict[str, Any] | None:
    """Runs `_audit_assembly_interference` on an exported multi-solid STEP file using OCP."""
    if not step_path or not os.path.isfile(step_path):
      return None
    ocp_py = (
        self._find_python_with_module("OCP")
        or self._find_python_with_module("build123d")
        or self._find_python_with_module("cadquery")
    )
    if not ocp_py:
      return None
    call_uid = uuid.uuid4().hex[:10]
    audit_json_path = os.path.join(
        self.scratch_dir, f"_freecad_ocp_audit_{call_uid}.json"
    )
    audit_driver_path = os.path.join(
        self.scratch_dir, f"_freecad_ocp_audit_{call_uid}.py"
    )
    enc_list = (
        list(enclosure_solid_indices) if enclosure_solid_indices else None
    )
    audit_budget_s = _resolve_interference_audit_budget(timeout_s)
    driver_src = textwrap.dedent(f"""\
        import json
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.STEPControl import STEPControl_Reader

        exec({ASSEMBLY_CONTACT_AUDIT_SRC!r}, globals())
        reader = STEPControl_Reader()
        if reader.ReadFile({step_path!r}) != IFSelect_RetDone:
          raise RuntimeError("Failed to read STEP file for interference audit.")
        reader.TransferRoots()
        shape = reader.OneShape()
        rep = _audit_assembly_interference(
            shape,
            enclosure_solid_indices={enc_list!r},
            audit_budget_s={audit_budget_s!r},
        )
        with open({audit_json_path!r}, "w", encoding="utf-8") as af:
          json.dump(rep, af)
        """)
    pathlib.Path(audit_driver_path).write_text(driver_src, encoding="utf-8")
    if os.path.exists(audit_json_path):
      os.remove(audit_json_path)
    proc, timeout_err = self.run_cmd_checked(
        [ocp_py, audit_driver_path],
        tool_name="freecad_execute_python",
        stage="interference_audit",
        timeout_s=timeout_s,
    )
    if timeout_err is not None or proc is None or proc.returncode != 0:
      return None
    if not os.path.isfile(audit_json_path):
      return None
    try:
      return json.loads(
          pathlib.Path(audit_json_path).read_text(encoding="utf-8")
      )
    except (OSError, ValueError):
      return None

  def _run_async_cad_tool(
      self,
      *,
      impl_fn: Callable[..., dict[str, Any]],
      impl_kwargs: Mapping[str, Any],
      tool_name: str,
      job_prefix: str,
      thread_name_prefix: str,
      initial_engine: str,
      sync_wait_s: float,
      timeout_s: float,
      include_run_start_ts: bool = False,
  ) -> dict[str, Any]:
    """Executes an open-source CAD tool with sync wait and async handoff."""
    call_uid = uuid.uuid4().hex[:10]
    async_job_id = f"{job_prefix}{call_uid}"
    done_ev = threading.Event()
    job_cancel_ev = threading.Event()
    outer_cancel_ev = get_active_cancel_event()
    result_box: dict[str, Any] = {}
    started_mono = _unbiased_working_clock_s()
    deadline_mono = started_mono + float(timeout_s)
    progress_meta: dict[str, Any] = {
        "engine": initial_engine,
        "timeout_s": float(timeout_s),
        "deadline_mono": deadline_mono,
    }
    if include_run_start_ts:
      progress_meta["run_start_ts"] = time.time()
    handed_off_ev = threading.Event()

    def _bg_exec() -> None:
      prev_ev = set_active_cancel_event(job_cancel_ev)
      prev_sink = set_active_liveness_sink(progress_meta)
      try:
        payload = impl_fn(
            precomputed_call_uid=call_uid,
            progress_meta=progress_meta,
            **impl_kwargs,
        )
        with self._cq_jobs_lock:
          if not result_box.get("cancelled_finalized"):
            result_box["payload"] = payload
      # Isolate worker thread failures so caller can re-raise or record status.
      except Exception as exc:  # pylint: disable=broad-exception-caught
        with self._cq_jobs_lock:
          if not result_box.get("cancelled_finalized"):
            result_box["exception"] = exc
            result_box["error"] = f"{type(exc).__name__}: {exc}"
            result_box["payload"] = {
                "status": "error",
                "ok": False,
                "tool": tool_name,
                "engine": str(progress_meta.get("engine") or initial_engine),
                "error": f"{type(exc).__name__}: {exc}",
            }
      finally:
        set_active_liveness_sink(prev_sink)
        set_active_cancel_event(prev_ev)
        with self._cq_jobs_lock:
          done_ev.set()
          if (
              handed_off_ev.is_set()
              and not result_box.get("cancelled_finalized")
              and isinstance(result_box.get("payload"), dict)
          ):
            self._persist_os_async_job_json(
                async_job_id, ".result.json", result_box["payload"]
            )

    worker_t = threading.Thread(
        target=_bg_exec,
        name=f"{thread_name_prefix}{async_job_id}",
        daemon=True,
    )
    worker_t.start()

    sync_deadline = started_mono + sync_wait_s
    while not done_ev.is_set():
      rem = sync_deadline - _unbiased_working_clock_s()
      if rem <= 0.0:
        break
      if outer_cancel_ev is not None and outer_cancel_ev.is_set():
        job_cancel_ev.set()
        done_ev.wait(timeout=2.0)
        break
      done_ev.wait(timeout=min(rem, 0.25))

    if done_ev.is_set():
      if "exception" in result_box:
        raise result_box["exception"]
      return dict(result_box["payload"])

    handed_off_ev.set()
    entry = {
        "job_id": async_job_id,
        "tool": tool_name,
        "engine": str(progress_meta.get("engine") or initial_engine),
        "started_mono": started_mono,
        "sync_wait_s": sync_wait_s,
        "timeout_s": float(timeout_s),
        "deadline_mono": deadline_mono,
        "done_event": done_ev,
        "cancel_event": job_cancel_ev,
        "thread": worker_t,
        "result_box": result_box,
        "progress_meta": progress_meta,
    }
    self._register_cadquery_async_job(async_job_id, entry)
    with self._cq_jobs_lock:
      if (
          done_ev.is_set()
          and not result_box.get("cancelled_finalized")
          and isinstance(result_box.get("payload"), dict)
      ):
        self._persist_os_async_job_json(
            async_job_id, ".result.json", result_box["payload"]
        )
    return self._build_cadquery_in_progress_payload(async_job_id, entry)

  def freecad_execute_python(
      self,
      python_code: str = "",
      output_step_name: str = "model.step",
      output_fcstd_name: str = "model.FCStd",
      render_views: bool = True,
      output_fcstd_path: str = "",
      output_step_path: str = "",
      output_stl_path: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      timeout_s: float | None = None,
      skip_export: bool = False,
      export_stl: bool | None = None,
      script_path: str = "",
      working_dir: str = "",
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Executes headless FreeCAD Python (`Part`/`PartDesign`/`Sketcher`) and exports B-Rep CAD.

    Saves native `.FCStd` + ISO-10303 `.STEP` + `.STL` (unless
    `skip_export=True`
    or `export_stl=False`), extracts OpenCASCADE B-Rep metrology and topology
    counts, and renders a 4-angle orthographic + isometric PNG inspection sheet.

    Args:
      python_code: FreeCAD Python script (`doc`, `FreeCAD`, `Part`, `Vector`,
        and `work_dir` are pre-populated; assign `result` or `shape` or add
        `Part::Feature` objects to `doc`). May be empty when polling `job_id` or
        cancelling `cancel_job_id`.
      output_step_name: Filename for the exported ISO-10303 `.STEP` solid.
      output_fcstd_name: Filename for the native parametric `.FCStd` document.
      render_views: Whether to render a multi-angle PNG inspection sheet.
      output_fcstd_path: Optional explicit output `.FCStd` file path.
      output_step_path: Optional explicit output `.STEP` file path.
      output_stl_path: Optional explicit output `.STL` file path.
      enclosure_solid_indices: Optional solid indices for multi-solid
        interference auditing.
      timeout_s: Optional execution timeout in seconds.
      skip_export: When True, runs `python_code` in read-only inspection mode
        without saving `.FCStd`/`.STEP`/`.STL`, rendering views, or running full
        `isValid()` / interference audits (ideal for inspecting large STEP
        assemblies and returning `result` JSON / `stdout`).
      export_stl: Controls `.STL` mesh generation (`None` exports `.STL` only
        when `render_views=True` and `skip_export=False`; `False` skips `.STL`
        and view rendering; `True` exports `.STL` unless `skip_export=True`).
      script_path: Optional path to a workspace `.py` script to execute in-place
        (alternative to inline `python_code`; defaults `working_dir` to the
        script's parent directory and adds it to `sys.path` for sibling
        imports).
      working_dir: Optional working directory for subprocess execution and
        relative imports/files.
      job_id: Optional async job identifier returned by a prior `in_progress`
        handoff to poll progress or fetch the completed result without
        re-running `python_code`.
      cancel_job_id: Optional async job identifier to cancel and reap its
        FreeCAD subprocess group cleanly.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running FreeCAD job off to non-error `in_progress` + `job_id`
        polling (caller values capped at `60s`; defaults to `45s` via
        `GEMCAD_FREECAD_SYNC_WAIT_S` when `timeout_s` is larger).

    Returns:
      Dictionary with `.FCStd`/`.STEP`/`.STL` paths (or
      `result`/`inspection_only`
      when `skip_export=True`), OpenCASCADE B-Rep metrology, and
      `multiview_6angle_png` / `viewport_png` paths, or non-error `in_progress`
      with `job_id` when execution exceeds `sync_wait_s`.
    """
    if str(cancel_job_id or "").strip():
      return self._cancel_cadquery_async_job(
          cancel_job_id, tool_name="freecad_execute_python"
      )
    if str(job_id or "").strip():
      return self._poll_cadquery_async_job(
          job_id,
          tool_name="freecad_execute_python",
          wait_s=sync_wait_s,
          timeout_s=timeout_s,
      )
    if (
        not str(python_code or "").strip()
        and not str(script_path or "").strip()
    ):
      return {
          "status": "error",
          "ok": False,
          "tool": "freecad_execute_python",
          "error_code": "invalid_arguments",
          "error": (
              "`python_code` or `script_path` is required unless polling"
              " `job_id` or cancelling `cancel_job_id`."
          ),
      }

    eff_timeout_s = _resolve_tool_watchdog(timeout_s, DEFAULT_TOOL_WATCHDOG_S)
    eff_sync_wait_s = _resolve_cadquery_sync_wait_s(
        sync_wait_s,
        eff_timeout_s=eff_timeout_s,
        env_var="GEMCAD_FREECAD_SYNC_WAIT_S",
    )
    impl_kwargs: dict[str, Any] = dict(
        python_code=python_code,
        output_step_name=output_step_name,
        output_fcstd_name=output_fcstd_name,
        render_views=render_views,
        output_fcstd_path=output_fcstd_path,
        output_step_path=output_step_path,
        output_stl_path=output_stl_path,
        enclosure_solid_indices=enclosure_solid_indices,
        timeout_s=timeout_s,
        skip_export=skip_export,
        export_stl=export_stl,
        script_path=script_path,
        working_dir=working_dir,
        **kwargs,
    )
    if eff_sync_wait_s is None:
      return self._freecad_execute_python_impl(**impl_kwargs)
    return self._run_async_cad_tool(
        impl_fn=self._freecad_execute_python_impl,
        impl_kwargs=impl_kwargs,
        tool_name="freecad_execute_python",
        job_prefix="fc_",
        thread_name_prefix="gemcad-fc-async-",
        initial_engine="freecad",
        sync_wait_s=eff_sync_wait_s,
        timeout_s=eff_timeout_s,
        include_run_start_ts=True,
    )

  def _freecad_execute_python_impl(
      self,
      python_code: str,
      output_step_name: str = "model.step",
      output_fcstd_name: str = "model.FCStd",
      render_views: bool = True,
      output_fcstd_path: str = "",
      output_step_path: str = "",
      output_stl_path: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      timeout_s: float | None = None,
      skip_export: bool = False,
      export_stl: bool | None = None,
      script_path: str = "",
      working_dir: str = "",
      precomputed_call_uid: str = "",
      progress_meta: dict[str, Any] | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Internal implementation of headless FreeCAD Python execution."""
    del kwargs
    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=python_code,
        file_path=script_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="freecad_execute_python",
        inline_param_name="python_code",
        file_param_name="script_path",
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    python_code = resolved_in.text
    resolved_script_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir
    py_path_entries = _build_pythonpath_entries(
        script_path=resolved_script_path,
        working_dir=eff_working_dir,
    )
    exec_env = _merge_pythonpath_env(py_path_entries)
    user_code_filename = resolved_script_path or "<freecad_user_code>"
    freecad_cmd = _discover_isolated_freecad_binary()
    freecad_sys_py = ""
    if not freecad_cmd:
      sys_py = _which_non_windows_apps("python3") or ""
      if sys_py and self._probe_python_modules(sys_py, ["FreeCAD"]).get(
          "FreeCAD", {}
      ).get("installed"):
        freecad_sys_py = sys_py
    if not freecad_cmd and not freecad_sys_py:
      return self._unavailable_response(
          "freecad_execute_python",
          "freecad",
          "Neither `freecadcmd` / `/opt/FreeCAD/AppRun` nor system `FreeCAD` is"
          " installed on this host.",
      )
    preflight_err = _preflight_opensource_python(
        python_code, tool_name="freecad_execute_python", engine="freecad"
    )
    if preflight_err is not None:
      return preflight_err

    eff_skip_export = bool(skip_export)
    eff_render_views = (
        bool(render_views)
        and not eff_skip_export
        and (export_stl is None or bool(export_stl))
    )
    need_stl = (not eff_skip_export) and (
        bool(output_stl_path)
        or bool(export_stl)
        or (export_stl is None and eff_render_views)
    )

    step_path = _resolve_safe_output_path(
        output_step_path,
        default_name=output_step_name or "model.step",
        scratch_dir=self.scratch_dir,
        working_dir=eff_working_dir,
    )
    fcstd_path = _resolve_safe_output_path(
        output_fcstd_path,
        default_name=output_fcstd_name or "model.FCStd",
        scratch_dir=self.scratch_dir,
        working_dir=eff_working_dir,
    )
    if output_stl_path:
      stl_path = _resolve_safe_output_path(
          output_stl_path,
          default_name="model.stl",
          scratch_dir=self.scratch_dir,
          working_dir=eff_working_dir,
      )
    else:
      stl_path = os.path.splitext(step_path)[0] + ".stl"
    if not eff_skip_export:
      os.makedirs(os.path.dirname(os.path.abspath(step_path)), exist_ok=True)
      os.makedirs(os.path.dirname(os.path.abspath(fcstd_path)), exist_ok=True)
      if need_stl:
        os.makedirs(os.path.dirname(os.path.abspath(stl_path)), exist_ok=True)
    else:
      os.makedirs(self.scratch_dir, exist_ok=True)
    call_uid = precomputed_call_uid or uuid.uuid4().hex[:10]
    if progress_meta is not None:
      progress_meta["step_path"] = step_path
    meta_json_path = os.path.join(
        self.scratch_dir, f"_freecad_result_{call_uid}.json"
    )
    error_json_path = os.path.join(
        self.scratch_dir, f"_freecad_error_{call_uid}.json"
    )
    driver_path = os.path.join(
        self.scratch_dir, f"_freecad_driver_{call_uid}.py"
    )
    runtime_introspect_path = _resolve_runtime_introspect_path()

    driver_src = textwrap.dedent(f"""\
        import importlib.util
        import json
        import os
        import sys
        import FreeCAD

        _error_path = {error_json_path!r}
        _runtime_introspect_path = {runtime_introspect_path!r}

        def _run_runtime_introspection(exc_obj, ns_dict, src_text):
          if not _runtime_introspect_path or not os.path.isfile(_runtime_introspect_path):
            return None
          try:
            _spec = importlib.util.spec_from_file_location(
                "_gemcad_runtime_introspect", _runtime_introspect_path
            )
            if _spec is None or _spec.loader is None:
              return None
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _fc_ver = ".".join(str(x) for x in FreeCAD.Version()[:3])
            _ver_str = f"freecad-{{_fc_ver}}" if _fc_ver else "freecad"
            return _mod.introspect_python_exception(
                exc_obj,
                engine="freecad",
                version=_ver_str,
                namespace=ns_dict,
                user_source=src_text,
                user_filenames=(
                    "<freecad_user_code>",
                    *getattr(_mod, "DEFAULT_USER_FILENAMES", ()),
                ),
            )
          except BaseException:
            return None

        _fc_home = FreeCAD.getHomePath()
        for _rel in ("lib", "../freecad-python3/lib"):
          _cand_lib = os.path.normpath(os.path.join(_fc_home, _rel))
          if os.path.isdir(_cand_lib) and _cand_lib not in sys.path:
            sys.path.insert(0, _cand_lib)
        sys.modules.pop("Part", None)
        import Part

        try:
          if not os.path.isdir(FreeCAD.getResourceDir()):
            _mat_res = os.path.normpath(
                os.path.join(_fc_home, "../../share/freecad/Mod/Material/Resources")
            )
            if os.path.isdir(_mat_res):
              import Materials
              _mp = FreeCAD.ParamGet(
                  "User parameter:BaseApp/Preferences/Mod/Material/Resources"
              )
              _mp.SetBool("UseMaterialsFromCustomDir", True)
              _mp.SetString("CustomMaterialsDir", _mat_res)
              Materials.MaterialManager().refresh()
        except Exception:
          pass

        try:
          import Mesh
        except ImportError:
          Mesh = None

        work_dir = {(eff_working_dir or self.scratch_dir)!r}
        for _gemcad_pp in reversed({py_path_entries!r}):
          if _gemcad_pp and _gemcad_pp not in sys.path:
            sys.path.insert(0, _gemcad_pp)
        doc = FreeCAD.newDocument("GemCadModel")
        ns = {{
            "__name__": "__main__",
            "FreeCAD": FreeCAD,
            "App": FreeCAD,
            "Part": Part,
            "Vector": FreeCAD.Vector,
            "Placement": FreeCAD.Placement,
            "Rotation": FreeCAD.Rotation,
            "doc": doc,
            "work_dir": work_dir,
        }}
        if {bool(resolved_script_path)!r}:
          ns["__file__"] = {resolved_script_path!r}
        user_code = {python_code!r}
        try:
          exec(compile(user_code, {user_code_filename!r}, "exec"), ns)
        except Exception as _user_exc:
          _rt_introspection = _run_runtime_introspection(
              _user_exc, ns, user_code
          )
          if _rt_introspection:
            try:
              with open(_error_path, "w", encoding="utf-8") as _ef:
                json.dump(
                    {{
                        "error_code": "runtime_api_error",
                        "error_type": type(_user_exc).__name__,
                        "runtime_introspection": _rt_introspection,
                    }},
                    _ef,
                )
            except Exception:
              pass
          raise

        doc = ns.get("doc") or FreeCAD.ActiveDocument or doc
        _skip_export_flag = {eff_skip_export!r}
        _need_stl_flag = {need_stl!r}
        if not _skip_export_flag:
          doc.recompute()

        _raw_res = ns.get("result")
        _user_result = None
        if _raw_res is not None and not isinstance(_raw_res, Part.Shape):
          try:
            _user_result = json.loads(json.dumps(_raw_res, default=str))
          except Exception:
            _user_result = str(_raw_res)

        explicit_shape = (
            _raw_res if isinstance(_raw_res, Part.Shape) else ns.get("shape")
        )
        if not _skip_export_flag and isinstance(explicit_shape, Part.Shape) and not doc.Objects:
          feat = doc.addObject("Part::Feature", "ResultSolid")
          feat.Shape = explicit_shape
          doc.recompute()

        export_objs = [
            obj for obj in doc.Objects
            if hasattr(obj, "Shape") and not obj.Shape.isNull() and obj.Shape.Faces
        ]
        if not _skip_export_flag and not export_objs and isinstance(explicit_shape, Part.Shape) and not explicit_shape.isNull():
          feat = doc.addObject("Part::Feature", "ResultSolid")
          feat.Shape = explicit_shape
          doc.recompute()
          export_objs = [feat]

        if not _skip_export_flag and not export_objs:
          raise RuntimeError("FreeCAD script produced no valid B-Rep solid/face shapes.")

        compound = None
        if export_objs:
          shapes = [obj.Shape for obj in export_objs]
          compound = shapes[0] if len(shapes) == 1 else Part.makeCompound(shapes)
        elif isinstance(explicit_shape, Part.Shape) and not explicit_shape.isNull():
          compound = explicit_shape

        if not _skip_export_flag:
          doc.saveAs({fcstd_path!r})
          Part.export(export_objs, {step_path!r})
          if _need_stl_flag and compound is not None:
            compound.exportStl({stl_path!r}, 0.05)

        payload = {{
            "freecad_version": ".".join(str(x) for x in FreeCAD.Version()[:3]),
            "occ_version": str(getattr(Part, "OCC_VERSION", "")),
        }}
        if _user_result is not None:
          payload["user_result"] = _user_result

        if compound is not None:
          bb = compound.BoundBox
          payload["bounding_box_mm"] = {{
              "x_min": round(float(bb.XMin), 6),
              "y_min": round(float(bb.YMin), 6),
              "z_min": round(float(bb.ZMin), 6),
              "x_max": round(float(bb.XMax), 6),
              "y_max": round(float(bb.YMax), 6),
              "z_max": round(float(bb.ZMax), 6),
              "size_xyz": [
                  round(float(bb.XLength), 6),
                  round(float(bb.YLength), 6),
                  round(float(bb.ZLength), 6),
              ],
          }}
          payload["topology_counts"] = {{
              "solids": len(compound.Solids),
              "shells": len(compound.Shells),
              "faces": len(compound.Faces),
              "wires": len(compound.Wires),
              "edges": len(compound.Edges),
              "vertices": len(getattr(compound, "Vertexes", getattr(compound, "Vertices", ()))),
          }}
          if not _skip_export_flag:
            com_vec = getattr(compound, "CenterOfMass", None) or getattr(compound, "CenterOfGravity", None)
            if com_vec is None and compound.Solids:
              total_v = sum(max(1e-12, float(s.Volume)) for s in compound.Solids)
              cx = sum(float(s.CenterOfMass.x) * float(s.Volume) for s in compound.Solids) / total_v
              cy = sum(float(s.CenterOfMass.y) * float(s.Volume) for s in compound.Solids) / total_v
              cz = sum(float(s.CenterOfMass.z) * float(s.Volume) for s in compound.Solids) / total_v
              com = [cx, cy, cz]
            elif com_vec is not None:
              com = [float(com_vec.x), float(com_vec.y), float(com_vec.z)]
            else:
              com = [float(bb.Center.x), float(bb.Center.y), float(bb.Center.z)]
            payload["volume_mm3"] = round(float(compound.Volume), 6)
            payload["surface_area_mm2"] = round(float(compound.Area), 6)
            payload["center_of_mass_mm"] = [round(c, 6) for c in com]
            payload["is_valid_brep"] = bool(compound.isValid())
            payload["is_closed"] = bool(
                all(s.isClosed() for s in compound.Solids)
                if compound.Solids
                else compound.isClosed()
            )
        with open({meta_json_path!r}, "w", encoding="utf-8") as mf:
          json.dump(payload, mf)
        """)
    pathlib.Path(driver_path).write_text(driver_src, encoding="utf-8")

    if os.path.exists(meta_json_path):
      os.remove(meta_json_path)
    if os.path.exists(error_json_path):
      os.remove(error_json_path)

    if freecad_cmd:
      base_lower = os.path.basename(freecad_cmd).lower()
      if base_lower.startswith("freecadcmd"):
        cmd = [freecad_cmd, driver_path]
      else:
        cmd = [freecad_cmd, "-c", driver_path]
    else:
      cmd = [freecad_sys_py, driver_path]

    code_low = (python_code or "").lower()
    is_step_import_script = any(
        tok in code_low
        for tok in ("import.insert", "part.read", ".step", ".stp")
    )
    if is_step_import_script and not eff_skip_export:
      timeout_remediation = (
          "For read-only `.STEP` inspection in FreeCAD, pass `skip_export=True,"
          " render_views=False` (or use `cadquery_or_build123d_execute(...,"
          " skip_export=True)` / `gemcad_query_model_db(file_path=...)`) so"
          " FreeCAD does not re-export `.FCStd`/`.STEP`/`.STL` or tessellate"
          " views after loading."
      )
    else:
      timeout_remediation = (
          "Simplify complex booleans, fillets, or pattern counts, pass"
          " `skip_export=True` for read-only inspection, or split large"
          " multi-part scripts into smaller steps."
      )
    proc, timeout_err = self.run_cmd_checked(
        cmd,
        tool_name="freecad_execute_python",
        cwd=eff_working_dir,
        env=exec_env,
        timeout_s=timeout_s,
        remediation=timeout_remediation,
    )
    if timeout_err is not None:
      return timeout_err
    assert proc is not None
    if proc.returncode != 0 or not os.path.isfile(meta_json_path):
      driver_err_info: dict[str, Any] = {}
      if os.path.isfile(error_json_path):
        try:
          parsed_err = json.loads(
              pathlib.Path(error_json_path).read_text(encoding="utf-8")
          )
          if isinstance(parsed_err, dict):
            driver_err_info = parsed_err
        except (OSError, ValueError):
          pass
      err_payload: dict[str, Any] = {
          "status": "error",
          "tool": "freecad_execute_python",
          "exit_code": proc.returncode,
          "stdout": proc.stdout[-2000:],
          "stderr": proc.stderr[-2000:],
          "error": format_subprocess_error_message(
              "FreeCAD Python execution failed.", proc.stderr, proc.stdout
          ),
      }
      if driver_err_info.get("error_code"):
        err_payload["error_code"] = str(driver_err_info["error_code"])
      rt_introspection = driver_err_info.get("runtime_introspection")
      if isinstance(rt_introspection, dict) and rt_introspection:
        err_payload["runtime_introspection"] = rt_introspection
      return err_payload

    brep_meta = json.loads(
        pathlib.Path(meta_json_path).read_text(encoding="utf-8")
    )
    user_result = brep_meta.pop("user_result", None)
    if "surface_area_mm2" in brep_meta:
      brep_meta["area_mm2"] = brep_meta.get("surface_area_mm2", 0)
    if "topology_counts" in brep_meta:
      brep_meta["faces"] = brep_meta.get("topology_counts", {}).get("faces", 0)

    if eff_skip_export:
      self.jobs_completed += 1
      out_payload: dict[str, Any] = {
          "status": "ok",
          "kernel": "freecad_opencascade",
          "inspection_only": True,
          "skip_export": True,
          "brep_metrology": brep_meta,
          "metrology": brep_meta,
      }
      if user_result is not None:
        out_payload["result"] = user_result
      if proc.stdout.strip():
        out_payload["stdout"] = proc.stdout[-4000:]
      return out_payload

    step_check = verify_step_file_header(step_path)
    fcstd_check = verify_fcstd_container(fcstd_path)
    tris: list[Any] = []
    stl_meta: dict[str, Any] = {}
    if need_stl and os.path.isfile(stl_path):
      tris, stl_meta = parse_stl_triangles_and_metrology(stl_path)

    multiview_png = ""
    if eff_render_views and tris:
      png_out = os.path.splitext(step_path)[0] + "_views.png"
      multiview_png = render_multiview_triangles_png(tris, png_out)

    self.active_step_path = step_path
    self.active_fcstd_path = fcstd_path
    if need_stl and os.path.isfile(stl_path):
      self.active_stl_path = stl_path
    self.jobs_completed += 1

    out_payload = {
        "status": "ok",
        "kernel": "freecad_opencascade",
        "fcstd_path": fcstd_path,
        "step_path": step_path,
        "stl_path": stl_path if (need_stl and os.path.isfile(stl_path)) else "",
        "fcstd_verification": fcstd_check,
        "step_verification": step_check,
        "brep_metrology": brep_meta,
        "metrology": brep_meta,
        "mesh_verification": stl_meta,
        "viewport_png": multiview_png,
        "multiview_6angle_png": multiview_png,
    }
    if user_result is not None:
      out_payload["result"] = user_result
    solid_count = int(
        brep_meta.get("topology_counts", {}).get("solids", 0) or 0
    )
    if solid_count > 1 and os.path.isfile(step_path):
      try:
        parsed_enc = _parse_enclosure_solid_indices(enclosure_solid_indices)
      except ValueError:
        parsed_enc = None
      audit_rep = self._audit_step_interference_via_ocp(
          step_path,
          enclosure_solid_indices=parsed_enc,
          timeout_s=timeout_s,
      )
      if audit_rep is not None:
        brep_meta["assembly_interference_audit"] = audit_rep
        out_payload["assembly_interference_audit"] = audit_rep
        out_payload["spatial_audit_passed"] = bool(
            audit_rep.get("spatial_audit_passed", False)
        )
    return out_payload

  def cadquery_or_build123d_execute(
      self,
      python_code: str = "",
      engine: str = "auto",
      export_step_name: str = "cq_model.step",
      output_step_path: str = "",
      output_stl_path: str = "",
      reference_stl_path: str = "",
      inspect_context_path: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      run_physics_check: bool = False,
      physics_fixed_solid_indices: str = "0",
      physics_gravity: str = "0,0,-9.81",
      physics_duration_s: float = 0.4,
      render_views: bool | None = None,
      return_inline_images: bool = True,
      export_stl: bool | None = None,
      stl_deflection: float | None = None,
      contact_tolerance_mm3: float = 0.0,
      ignore_nominal_bearing_contact: bool = False,
      declared_interferences_json: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      expected_parts: Sequence[str] | str | None = None,
      export_per_solid_stls: bool = False,
      run_interference_audit: bool = True,
      persist_script_path: str = "",
      save_script: bool = False,
      skip_export: bool = False,
      preserve_step_colors: bool = True,
      script_path: str = "",
      working_dir: str = "",
      extra_pythonpath: Sequence[str] | str | None = None,
      timeout_s: float | None = None,
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Runs parametric `cadquery` or `build123d` scripts and exports `.STEP` + `.STL` + `.SVG`/`.PNG`.

    Args:
      python_code: Parametric Python script assigning `result` / `part` /
        `model` using `cadquery` (`cq.Workplane` / `cq.Assembly`) or `build123d`
        (`BuildPart` / `Part` / `Compound` with `Joint` mates). May be empty
        when polling `job_id` or cancelling `cancel_job_id`. For read-only STEP
        inspection or clearance queries, pass `skip_export=True` and use the
        pre-loaded binary-cached `gemcad_load_step_cached(path)` and broad-phase
        `gemcad_exact_clearance(path, aabb_margin_mm=5.0)` helpers to avoid cold
        STEP re-parsing.
      engine: `'auto'`, `'cadquery'`, or `'build123d'`.
      export_step_name: Filename for the exported ISO-10303 `.STEP` model.
      output_step_path: Optional explicit output `.STEP` path.
      output_stl_path: Optional explicit output `.STL` path.
      reference_stl_path: Optional reference `.STL` mesh path; when provided,
        computes universal 3D `cKDTree` bidirectional surface distance, volume
        ratio, and 3D coordinates of largest excess/missing surface regions.
      inspect_context_path: Optional `.pdf`, `.png`, or `.stl` context path to
        inspect (high-DPI quadrant zoom crops + selectable PDF text or mesh
        slices).
      section_plane: Optional non-destructive inspection slice plane (`'xz'` /
        `'y'`, `'yz'` / `'x'`, `'xy'` / `'z'`, or `'quarter'` / `'cutaway'`) to
        render a true OpenCASCADE B-Rep cross-section PNG (`section_cut_png`)
        without modifying the exported full `.STEP`/`.STL`.
      section_offset_mm: Optional slice plane offset in mm relative to the
        bounding-box center along the cut normal (default `0.0`).
      run_physics_check: When True on a multi-solid mechanism/locomotion
        assembly, runs a real MuJoCo rigid-body gravity simulation
        (`physics_check`).
      physics_fixed_solid_indices: Comma-separated solid indices to fix in
        MuJoCo (`'0'` or `'largest'`).
      physics_gravity: Gravity vector in m/s^2 (`'0,0,-9.81'`).
      physics_duration_s: Simulation duration in seconds (`0.4`).
      render_views: Whether to render orthographic/isometric 2x2 contact-sheet
        preview PNGs and SVG projections (defaults to `False` when
        `export_stl=False`, else `True`).
      return_inline_images: When True (default), the MCP server attaches
        rendered 2x2 contact sheets (`viewport_png`, and `section_cut_png` when
        `section_plane` is set) inline as MCP `ImageContent` so you can inspect
        geometry without extra file-read turns. Set False to suppress inline
        image blocks.
      export_stl: Optional explicit override to enable/skip `.STL` export when
        not needed by preview rendering, mesh comparison, or physics checks.
      stl_deflection: Optional explicit linear tessellation deflection in mm for
        `.STL` export. When provided, applies that exact global deflection to
        deliverable `.STL` meshes without auto-scaling. When omitted, small
        parts/fasteners (`<= 250 mm`) remain at crisp default deflection while
        very large meter-scale solids (`> 500 mm`, or `> 250 mm` for
        preview-only meshes) use bounded per-solid deflection.
      contact_tolerance_mm3: Optional overlap volume threshold in `mm^3` below
        which tiny Hertzian/rolling-contact overlaps are classified under
        `nominal_contact_pairs` instead of `colliding_pairs` (default `0.0`).
      ignore_nominal_bearing_contact: When True and `contact_tolerance_mm3` is
        `0.0`, treats tiny `< 1.0 mm^3` rolling-element bearing contact overlaps
        as `nominal_contact_pairs` instead of hard collisions.
      declared_interferences_json: Optional JSON list of intentional press-fit
        solid pairs, e.g. `[{"solids": [3, 7], "max_penetration_mm": 0.03}]`.
        Declared pairs whose overlap stays within the bound are reported in
        `declared_interference_pairs` instead of `colliding_pairs`.
      export_per_solid_stls: When True on a multi-body Compound/Assembly,
        exports each solid individually to `<stem>_solid_<idx>.stl` and returns
        a `per_solid_stls` manifest list (useful for multi-material Blender
        renders and WebGL viewers).
      run_interference_audit: When True (default), runs the time-budgeted
        OpenCASCADE multi-solid interference and mating-contact audit after
        `.STEP` export. Set False to skip interference auditing on dense
        multi-solid assemblies while keeping `.STEP`/`.STL`/metrology/renders.
      persist_script_path: Optional file path where the executed `python_code`
        source is saved so iterative edits keep a persistent versioned geometry
        script on disk.
      save_script: When True (and `persist_script_path` is empty), saves the
        executed `python_code` alongside the exported `.STEP` as `<stem>.py`.
      skip_export: When True, runs `python_code` in read-only inspection mode
        without requiring a `result` shape or exporting `.STEP`/`.STL`/`.SVG`.
      preserve_step_colors: When True (default), extracts per-solid RGB colors
        from OpenCASCADE XCAF / STEP `COLOUR_RGB` or Build123d/CadQuery
        `shape.color` attributes and preserves them in multiview renders
        (falling back to distinct palette colors only for uncolored solids in
        multi-body assemblies).
      script_path: Optional path to a workspace `.py` script to execute in-place
        (alternative to inline `python_code`; defaults `working_dir` to the
        script's parent directory and prepends it to `sys.path`/`PYTHONPATH` for
        multi-file sibling imports).
      working_dir: Optional working directory for subprocess execution and
        relative imports/files.
      extra_pythonpath: Optional extra module search directories (list of paths,
        JSON list string, or OS `os.pathsep`-delimited string) prepended to
        `sys.path` and `PYTHONPATH` (e.g. plugin shared libraries).
      timeout_s: Optional subprocess watchdog budget in seconds. Leave unset
        (`None`, recommended) for the default `240s` watchdog with automatic
        `45s` non-error `in_progress` handoff and live CPU/I/O liveness — avoid
        passing small `timeout_s` (`<= 45s`) on STEP loads or booleans. When
        polling `job_id`, pass a larger `timeout_s` (e.g. `timeout_s=300`) to
        extend an actively computing job's live deadline without killing it.
      job_id: Optional async job identifier returned by a prior `in_progress`
        handoff. Polls live phase progress, `liveness`
        (`computing`/`idle_suspected`/`idle_stalled`, `process_working`), and
        `remaining_s` or returns the completed payload without re-running
        `python_code`; pass a larger `timeout_s` to extend the live deadline
        when `process_working=True`.
      cancel_job_id: Optional async job identifier to cancel and reap its
        OpenCASCADE subprocess group cleanly.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running build off to non-error `in_progress` + `job_id` polling
        (caller values capped at `60s`; defaults to `45s` via
        `GEMCAD_CADQUERY_SYNC_WAIT_S` and scales below shorter `timeout_s` so
        async handoff stays active).

    Returns:
      Dictionary with `.STEP`, `.STL`, `.SVG`, multi-angle `.PNG` paths,
      optional `section_cut_png`, `joint_constraint_summary`, and exact
      OpenCASCADE (`OCP`) B-Rep metrology, including
      `assembly_interference_audit` (collisions plus the mating-contact graph:
      `mechanically_connected`, `floating_solids`, `near_miss_gaps`), or
      non-error `in_progress` with `job_id` when execution exceeds
      `sync_wait_s`.
    """
    del return_inline_images
    if str(cancel_job_id or "").strip():
      return self._cancel_cadquery_async_job(cancel_job_id)
    if str(job_id or "").strip():
      return self._poll_cadquery_async_job(
          job_id, wait_s=sync_wait_s, timeout_s=timeout_s
      )
    if (
        not str(python_code or "").strip()
        and not str(script_path or "").strip()
        and not str(inspect_context_path or "").strip()
    ):
      return {
          "status": "error",
          "ok": False,
          "tool": "cadquery_or_build123d_execute",
          "error_code": "invalid_arguments",
          "error": (
              "`python_code` or `script_path` is required unless polling"
              " `job_id`, cancelling `cancel_job_id`, or passing"
              " `inspect_context_path`."
          ),
      }

    eff_timeout_s = _resolve_tool_watchdog(
        timeout_s, DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S
    )
    eff_sync_wait_s = _resolve_cadquery_sync_wait_s(
        sync_wait_s, eff_timeout_s=eff_timeout_s
    )
    impl_kwargs: dict[str, Any] = dict(
        python_code=python_code,
        engine=engine,
        export_step_name=export_step_name,
        output_step_path=output_step_path,
        output_stl_path=output_stl_path,
        reference_stl_path=reference_stl_path,
        inspect_context_path=inspect_context_path,
        section_plane=section_plane,
        section_offset_mm=section_offset_mm,
        run_physics_check=run_physics_check,
        physics_fixed_solid_indices=physics_fixed_solid_indices,
        physics_gravity=physics_gravity,
        physics_duration_s=physics_duration_s,
        render_views=render_views,
        export_stl=export_stl,
        stl_deflection=stl_deflection,
        contact_tolerance_mm3=contact_tolerance_mm3,
        ignore_nominal_bearing_contact=ignore_nominal_bearing_contact,
        declared_interferences_json=declared_interferences_json,
        enclosure_solid_indices=enclosure_solid_indices,
        expected_parts=expected_parts,
        export_per_solid_stls=export_per_solid_stls,
        run_interference_audit=run_interference_audit,
        persist_script_path=persist_script_path,
        save_script=save_script,
        skip_export=skip_export,
        preserve_step_colors=preserve_step_colors,
        script_path=script_path,
        working_dir=working_dir,
        extra_pythonpath=extra_pythonpath,
        timeout_s=timeout_s,
        **kwargs,
    )
    if eff_sync_wait_s is None:
      return self._cadquery_or_build123d_execute_impl(**impl_kwargs)
    return self._run_async_cad_tool(
        impl_fn=self._cadquery_or_build123d_execute_impl,
        impl_kwargs=impl_kwargs,
        tool_name="cadquery_or_build123d_execute",
        job_prefix="cq_",
        thread_name_prefix="gemcad-cq-async-",
        initial_engine=engine or "auto",
        sync_wait_s=eff_sync_wait_s,
        timeout_s=eff_timeout_s,
    )

  def _cadquery_or_build123d_execute_impl(
      self,
      python_code: str,
      engine: str = "auto",
      export_step_name: str = "cq_model.step",
      output_step_path: str = "",
      output_stl_path: str = "",
      reference_stl_path: str = "",
      inspect_context_path: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      run_physics_check: bool = False,
      physics_fixed_solid_indices: str = "0",
      physics_gravity: str = "0,0,-9.81",
      physics_duration_s: float = 0.4,
      render_views: bool | None = None,
      export_stl: bool | None = None,
      stl_deflection: float | None = None,
      contact_tolerance_mm3: float = 0.0,
      ignore_nominal_bearing_contact: bool = False,
      declared_interferences_json: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      expected_parts: Sequence[str] | str | None = None,
      export_per_solid_stls: bool = False,
      run_interference_audit: bool = True,
      persist_script_path: str = "",
      save_script: bool = False,
      skip_export: bool = False,
      preserve_step_colors: bool = True,
      script_path: str = "",
      working_dir: str = "",
      extra_pythonpath: Sequence[str] | str | None = None,
      timeout_s: float | None = None,
      precomputed_call_uid: str = "",
      progress_meta: dict[str, Any] | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Synchronous execution core for `cadquery_or_build123d_execute`."""
    skip_preflight_lint = bool(kwargs.get("skip_preflight_lint", False))
    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=python_code,
        file_path=script_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="cadquery_or_build123d_execute",
        inline_param_name="python_code",
        file_param_name="script_path",
        allow_empty=bool(str(inspect_context_path or "").strip()),
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    python_code = resolved_in.text
    resolved_script_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir
    py_path_entries = _build_pythonpath_entries(
        script_path=resolved_script_path,
        working_dir=eff_working_dir,
        extra_pythonpath=extra_pythonpath,
    )
    exec_env = _merge_pythonpath_env(py_path_entries)
    user_code_filename = resolved_script_path or "<ocp_user_code>"
    try:
      declared_specs = parse_declared_interferences(declared_interferences_json)
    except ValueError as exc:
      return {
          "status": "error",
          "tool": "cadquery_or_build123d_execute",
          "error": f"Invalid declared_interferences_json: {exc}",
      }
    try:
      parsed_enclosure_indices = _parse_enclosure_solid_indices(
          enclosure_solid_indices
      )
    except ValueError as exc:
      return {
          "status": "error",
          "tool": "cadquery_or_build123d_execute",
          "error": f"Invalid enclosure_solid_indices: {exc}",
      }
    parsed_expected_parts = _parse_expected_parts(expected_parts)
    req_engine = engine.strip().lower() or "auto"
    if req_engine not in ("auto", "cadquery", "build123d"):
      return {
          "status": "error",
          "error": (
              f"Unsupported engine {engine!r}; expected 'auto', 'cadquery', or"
              " 'build123d'."
          ),
      }

    cq_py = self._find_python_with_module("cadquery")
    b123d_py = self._find_python_with_module("build123d")

    chosen_engine = req_engine
    if req_engine == "auto":
      prefers_b123d = any(
          tok in python_code
          for tok in ("build123d", "BuildPart", "BuildSketch", "BuildLine")
      )
      if prefers_b123d and b123d_py:
        chosen_engine = "build123d"
      elif cq_py:
        chosen_engine = "cadquery"
      elif b123d_py:
        chosen_engine = "build123d"
      else:
        chosen_engine = "build123d" if prefers_b123d else "cadquery"

    py_bin = cq_py if chosen_engine == "cadquery" else b123d_py
    if not py_bin:
      return self._unavailable_response(
          "cadquery_or_build123d_execute",
          chosen_engine,
          f"Python library `{chosen_engine}` (`OCP` OpenCASCADE kernel) is not"
          " installed.",
      )
    if not skip_preflight_lint:
      preflight_err = _preflight_opensource_python(
          python_code,
          tool_name="cadquery_or_build123d_execute",
          engine=chosen_engine,
      )
      if preflight_err is not None:
        preflight_err["engine"] = chosen_engine
        return preflight_err

    def _resolve_safe_export_path(
        raw_path: str, default_name: str, kind_label: str
    ) -> tuple[str, str]:
      raw_clean = str(raw_path or default_name).strip()
      expanded = os.path.expanduser(raw_clean)
      has_dir = bool(os.path.dirname(expanded))
      if has_dir and os.path.isabs(expanded):
        resolved = os.path.realpath(expanded)
        if resolved.startswith(
            ("/nonexistent/workspace/", "/Volumes/nonexistent/workspace/")
        ):
          safe_path = os.path.join(
              self.scratch_dir, os.path.basename(resolved) or default_name
          )
          warn = (
              f"Refused to write {kind_label} inside CitC ({resolved}); "
              f"wrote to session scratch path {safe_path} instead."
          )
          return safe_path, warn
        os.makedirs(os.path.dirname(resolved), exist_ok=True)
        return resolved, ""
      return (
          os.path.join(
              self.scratch_dir, os.path.basename(expanded or default_name)
          ),
          "",
      )

    if output_step_path:
      step_path, step_warn = _resolve_safe_export_path(
          output_step_path, "cq_model.step", "STEP"
      )
    else:
      step_path, step_warn = _resolve_safe_export_path(
          str(export_step_name or "cq_model.step"), "cq_model.step", "STEP"
      )
    if output_stl_path:
      stl_path, stl_warn = _resolve_safe_export_path(
          output_stl_path, "cq_model.stl", "STL"
      )
    else:
      stl_path, stl_warn = os.path.splitext(step_path)[0] + ".stl", ""
    export_path_warning = " ".join(w for w in (step_warn, stl_warn) if w)
    svg_path = os.path.splitext(step_path)[0] + ".svg"
    req_section_plane = str(section_plane or "").strip().lower()
    req_section_offset = float(section_offset_mm or 0.0)
    section_stl_path = (
        os.path.splitext(step_path)[0] + "_section.stl"
        if req_section_plane
        else ""
    )
    eff_render_views = (
        bool(render_views)
        if render_views is not None
        else (False if export_stl is False else True)
    )
    eff_contact_tol_mm3 = max(0.0, float(contact_tolerance_mm3 or 0.0))
    if ignore_nominal_bearing_contact and eff_contact_tol_mm3 <= 0.0:
      eff_contact_tol_mm3 = 1.0
    need_stl = (
        bool(output_stl_path)
        or bool(export_stl)
        or (export_stl is None and eff_render_views)
        or bool(reference_stl_path)
        or bool(run_physics_check)
    )
    preview_only_stl = bool(
        need_stl
        and not output_stl_path
        and not bool(export_stl)
        and not reference_stl_path
        and not run_physics_check
    )
    eff_stl_deflection: float | None = None
    if stl_deflection is not None:
      try:
        parsed_def = float(stl_deflection)
      except (TypeError, ValueError):
        return {
            "status": "error",
            "error": (
                f"Invalid stl_deflection {stl_deflection!r}; expected a"
                " positive finite number in mm."
            ),
        }
      if not math.isfinite(parsed_def) or parsed_def <= 0.0:
        return {
            "status": "error",
            "error": (
                f"Invalid stl_deflection {stl_deflection!r}; expected a"
                " positive finite number in mm."
            ),
        }
      eff_stl_deflection = parsed_def
    os.makedirs(os.path.dirname(os.path.abspath(step_path)), exist_ok=True)
    if need_stl:
      os.makedirs(os.path.dirname(os.path.abspath(stl_path)), exist_ok=True)
    persisted_script_path = ""
    raw_persist_path = str(persist_script_path or "").strip()
    if raw_persist_path:
      expanded_sp = os.path.expanduser(raw_persist_path)
      persisted_script_path = os.path.abspath(
          expanded_sp
          if os.path.isabs(expanded_sp)
          else os.path.join(self.scratch_dir, expanded_sp)
      )
    elif save_script:
      persisted_script_path = os.path.abspath(
          os.path.splitext(step_path)[0] + ".py"
      )
    if persisted_script_path:
      os.makedirs(os.path.dirname(persisted_script_path), exist_ok=True)
      script_text = (
          python_code if python_code.endswith("\n") else f"{python_code}\n"
      )
      pathlib.Path(persisted_script_path).write_text(
          script_text, encoding="utf-8"
      )
    step_stem_prefix = os.path.splitext(step_path)[0]
    call_uid = precomputed_call_uid or uuid.uuid4().hex[:10]
    meta_json_path = os.path.join(
        self.scratch_dir, f"_ocp_result_{call_uid}.json"
    )
    phase_json_path = os.path.join(
        self.scratch_dir, f"_ocp_phase_{call_uid}.json"
    )
    error_json_path = os.path.join(
        self.scratch_dir, f"_ocp_error_{call_uid}.json"
    )
    driver_path = os.path.join(self.scratch_dir, f"_ocp_driver_{call_uid}.py")
    if progress_meta is not None:
      progress_meta["engine"] = chosen_engine
      progress_meta["phase_json_path"] = phase_json_path
      progress_meta["step_path"] = "" if skip_export else step_path
    eff_timeout_s = _resolve_tool_watchdog(
        timeout_s, DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S
    )
    eff_run_interference_audit = bool(run_interference_audit)
    eff_audit_budget_s = _resolve_interference_audit_budget(eff_timeout_s)
    eff_skip_export = bool(skip_export)
    allow_inspection_no_result = eff_skip_export or (
        not output_step_path
        and not export_step_name
        and export_stl is not None
        and not export_stl
        and not eff_render_views
    )
    rem_label = f">{round(eff_timeout_s, 1)}s"
    runtime_introspect_path = _resolve_runtime_introspect_path()

    driver_src = textwrap.dedent(f"""\
        import importlib.util
        import inspect
        import json
        import os
        import sys
        import time
        import traceback

        _t0 = time.monotonic()
        _eff_timeout_s = {float(eff_timeout_s)!r}
        _soft_deadline = _t0 + max(
            5.0, _eff_timeout_s - min(18.0, max(6.0, 0.1 * _eff_timeout_s))
        )
        _phase_path = {phase_json_path!r}
        _error_path = {error_json_path!r}
        _runtime_introspect_path = {runtime_introspect_path!r}
        _chosen_engine_name = {chosen_engine!r}
        _timings = {{}}
        _gemcad_warnings = []

        def _mark_phase(name):
          now = time.monotonic()
          try:
            with open(_phase_path, "w", encoding="utf-8") as pf:
              json.dump({{"phase": name, "elapsed_s": round(now - _t0, 3), "timings_s": _timings}}, pf)
          except Exception:
            pass

        def _write_driver_error(err_dict):
          try:
            with open(_error_path, "w", encoding="utf-8") as ef:
              json.dump(err_dict, ef)
          except Exception:
            pass

        def _run_runtime_introspection(exc_obj, ns_dict, src_text):
          if not _runtime_introspect_path or not os.path.isfile(_runtime_introspect_path):
            return None
          try:
            _spec = importlib.util.spec_from_file_location(
                "_gemcad_runtime_introspect", _runtime_introspect_path
            )
            if _spec is None or _spec.loader is None:
              return None
            _mod = importlib.util.module_from_spec(_spec)
            _spec.loader.exec_module(_mod)
            _eng_mod = sys.modules.get(_chosen_engine_name)
            _eng_ver = str(getattr(_eng_mod, "__version__", "") or "")
            _ver_str = (
                f"{{_chosen_engine_name}}-{{_eng_ver}}"
                if _eng_ver
                else _chosen_engine_name
            )
            return _mod.introspect_python_exception(
                exc_obj,
                engine=_chosen_engine_name,
                version=_ver_str,
                namespace=ns_dict,
                user_source=src_text,
            )
          except BaseException:
            return None

        def _collect_geometry_diagnostics(ns_dict, prepop_vals):
          diags = []
          for _k, _v in ns_dict.items():
            if str(_k).startswith("_"):
              continue
            if _k in prepop_vals and _v is prepop_vals[_k]:
              continue
            if isinstance(_v, type):
              continue
            _shp = _v
            _src_type = type(_v).__name__
            if _src_type == "BuildPart" or (hasattr(_v, "part") and not hasattr(_v, "wrapped")):
              _cand = getattr(_v, "part", None) or getattr(_v, "_obj", None)
              if _cand is not None:
                _shp = _cand
            elif _src_type == "BuildSketch" or (hasattr(_v, "sketch") and not hasattr(_v, "wrapped")):
              _cand = getattr(_v, "sketch", None) or getattr(_v, "_obj", None)
              if _cand is not None:
                _shp = _cand
            elif _src_type == "BuildLine" or (hasattr(_v, "line") and not hasattr(_v, "wrapped")):
              _cand = getattr(_v, "line", None) or getattr(_v, "_obj", None)
              if _cand is not None:
                _shp = _cand
            elif _src_type == "Workplane" and hasattr(_v, "val"):
              try:
                _shp = _v.val()
              except Exception:
                pass
            _has_geom = any(
                callable(getattr(_shp, _attr, None))
                for _attr in ("solids", "faces", "edges", "Solids", "Faces", "Edges", "bounding_box", "BoundingBox")
            )
            if not _has_geom:
              continue
            def _get_entities(obj, *names):
              for _nm in names:
                _fn = getattr(obj, _nm, None)
                if callable(_fn):
                  try:
                    return list(_fn())
                  except Exception:
                    return []
              return []
            _solids_n = len(_get_entities(_shp, "solids", "Solids"))
            _faces_n = len(_get_entities(_shp, "faces", "Faces"))
            _edge_list = _get_entities(_shp, "edges", "Edges")
            _edges_n = len(_edge_list)
            _min_edge_len = None
            for _ed in _edge_list[:2000]:
              try:
                _el_raw = getattr(_ed, "length", None)
                if _el_raw is None:
                  _el_fn = getattr(_ed, "Length", None)
                  _el_raw = _el_fn() if callable(_el_fn) else None
                elif callable(_el_raw):
                  _el_raw = _el_raw()
                if _el_raw is not None:
                  _el_val = float(_el_raw)
                  if _el_val > 0.0 and (_min_edge_len is None or _el_val < _min_edge_len):
                    _min_edge_len = _el_val
              except Exception:
                pass
            if _min_edge_len is not None:
              _min_edge_len = round(_min_edge_len, 4)
            _bbox_str = None
            _bbox_dict = None
            try:
              if callable(getattr(_shp, "bounding_box", None)):
                _bb = _shp.bounding_box()
                _x0 = round(float(getattr(_bb, "xmin", _bb.min.X)), 3)
                _y0 = round(float(getattr(_bb, "ymin", _bb.min.Y)), 3)
                _z0 = round(float(getattr(_bb, "zmin", _bb.min.Z)), 3)
                _x1 = round(float(getattr(_bb, "xmax", _bb.max.X)), 3)
                _y1 = round(float(getattr(_bb, "ymax", _bb.max.Y)), 3)
                _z1 = round(float(getattr(_bb, "zmax", _bb.max.Z)), 3)
                _bbox_dict = {{"x": [_x0, _x1], "y": [_y0, _y1], "z": [_z0, _z1]}}
                _bbox_str = f"x=[{{_x0}}..{{_x1}}], y=[{{_y0}}..{{_y1}}], z=[{{_z0}}..{{_z1}}]"
              elif callable(getattr(_shp, "BoundingBox", None)):
                _bb = _shp.BoundingBox()
                _x0 = round(float(_bb.xmin), 3)
                _y0 = round(float(_bb.ymin), 3)
                _z0 = round(float(_bb.zmin), 3)
                _x1 = round(float(_bb.xmax), 3)
                _y1 = round(float(_bb.ymax), 3)
                _z1 = round(float(_bb.zmax), 3)
                _bbox_dict = {{"x": [_x0, _x1], "y": [_y0, _y1], "z": [_z0, _z1]}}
                _bbox_str = f"x=[{{_x0}}..{{_x1}}], y=[{{_y0}}..{{_y1}}], z=[{{_z0}}..{{_z1}}]"
            except Exception:
              pass
            _summary_parts = [f"solids={{_solids_n}}", f"faces={{_faces_n}}", f"edges={{_edges_n}}"]
            if _min_edge_len is not None:
              _summary_parts.append(f"min_edge_mm={{_min_edge_len}}")
            if _bbox_str:
              _summary_parts.append(f"bbox=({{_bbox_str}})")
            diags.append({{
                "name": str(_k),
                "type": _src_type,
                "solids": _solids_n,
                "faces": _faces_n,
                "edges": _edges_n,
                "min_edge_length_mm": _min_edge_len,
                "bbox_mm": _bbox_dict,
                "summary": f"{{_k}} ({{_src_type}}): " + ", ".join(_summary_parts),
            }})
            if len(diags) >= 12:
              break
          return diags

        engine = {chosen_engine!r}
        work_dir = {(eff_working_dir or self.scratch_dir)!r}
        for _gemcad_pp in reversed({py_path_entries!r}):
          if _gemcad_pp and _gemcad_pp not in sys.path:
            sys.path.insert(0, _gemcad_pp)
        ns = {{"__name__": "__main__", "work_dir": work_dir}}
        if {bool(resolved_script_path)!r}:
          ns["__file__"] = {resolved_script_path!r}
        if engine == "build123d":
          try:
            import build123d as _bd_pre
            ns["bd"] = _bd_pre
            for _sym_name in (
                "Part",
                "Sketch",
                "BuildPart",
                "BuildSketch",
                "BuildLine",
                "Box",
                "Cylinder",
                "Sphere",
                "Cone",
                "Torus",
                "Wedge",
                "Circle",
                "Rectangle",
                "RectangleRounded",
                "RegularPolygon",
                "Polygon",
                "Polyline",
                "Line",
                "CenterArc",
                "RadiusArc",
                "ThreePointArc",
                "Spline",
                "Locations",
                "PolarLocations",
                "GridLocations",
                "HexLocations",
                "Rotation",
                "extrude",
                "revolve",
                "loft",
                "sweep",
                "fillet",
                "chamfer",
                "offset",
                "shell",
                "make_face",
                "add",
                "mirror",
                "export_step",
                "export_stl",
                "import_step",
                "Joint",
                "RigidJoint",
                "RevoluteJoint",
                "CylindricalJoint",
                "LinearJoint",
                "BallJoint",
                "Shape",
                "Compound",
                "Solid",
                "Shell",
                "Face",
                "Wire",
                "Edge",
                "Vertex",
                "ShapeList",
                "Axis",
                "Plane",
                "Location",
                "Pos",
                "Rot",
                "Vector",
                "Mode",
                "Align",
                "GeomType",
                "SortBy",
                "Select",
                "Transition",
            ):
              try:
                _sym_val = getattr(_bd_pre, _sym_name, None)
                if _sym_val is not None:
                  ns[_sym_name] = _sym_val
              except (ImportError, AttributeError):
                pass
          except ImportError:
            pass
          try:
            import OCP as _ocp_pre
            ns["OCP"] = _ocp_pre
          except ImportError:
            pass

        def _gemcad_load_step_cached(step_path, cache_dir=None, as_ocp=False):
          import hashlib as _hl
          abs_p = os.path.abspath(os.path.expanduser(str(step_path)))
          if not os.path.isfile(abs_p):
            raise FileNotFoundError(f"STEP file not found: {{abs_p}}")
          st_info = os.stat(abs_p)
          c_dir = (
              os.path.abspath(os.path.expanduser(str(cache_dir)))
              if cache_dir
              else os.path.join(
                  os.path.expanduser("~"), ".cache", "gemcad", "step_brep"
              )
          )
          os.makedirs(c_dir, exist_ok=True)
          key_raw = f"{{abs_p}}|{{st_info.st_size}}|{{st_info.st_mtime_ns}}"
          key_hex = _hl.sha256(key_raw.encode("utf-8")).hexdigest()[:24]
          brep_path = os.path.join(c_dir, f"{{key_hex}}.brep")
          from OCP.TopoDS import TopoDS_Shape
          raw_shape = TopoDS_Shape()
          loaded_cache = False
          if os.path.isfile(brep_path) and os.path.getsize(brep_path) > 0:
            try:
              from OCP.BinTools import BinTools
              if BinTools.Read_s(raw_shape, brep_path) and not raw_shape.IsNull():
                loaded_cache = True
            except Exception:
              loaded_cache = False
          if not loaded_cache:
            from OCP.STEPControl import STEPControl_Reader
            from OCP.IFSelect import IFSelect_RetDone
            reader = STEPControl_Reader()
            rc = reader.ReadFile(abs_p)
            if rc != IFSelect_RetDone:
              raise RuntimeError(f"STEPControl_Reader failed (code={{rc}}) on {{abs_p}}")
            reader.TransferRoots()
            raw_shape = reader.OneShape()
            if raw_shape.IsNull():
              raise RuntimeError(f"STEPControl_Reader produced null shape for {{abs_p}}")
            try:
              from OCP.BinTools import BinTools
              tmp_brep = f"{{brep_path}}.{{os.getpid()}}.tmp"
              if BinTools.Write_s(raw_shape, tmp_brep):
                os.replace(tmp_brep, brep_path)
            except Exception:
              pass
          if as_ocp:
            return raw_shape
          if engine == "build123d":
            try:
              import build123d as _bd_c
              return _bd_c.Shape.cast(raw_shape)
            except Exception:
              return raw_shape
          if engine == "cadquery":
            try:
              import cadquery as _cq_c
              return _cq_c.Shape.cast(raw_shape)
            except Exception:
              return raw_shape
          return raw_shape

        def _gemcad_exact_clearance(
            step_path_or_shapes,
            *,
            max_pairs=200,
            aabb_margin_mm=5.0,
            solid_indices=None,
        ):
          from OCP.Bnd import Bnd_Box
          from OCP.BRepBndLib import BRepBndLib
          from OCP.BRepExtrema import BRepExtrema_DistShapeShape
          from OCP.TopAbs import TopAbs_SOLID
          from OCP.TopExp import TopExp_Explorer
          solids = []
          if isinstance(step_path_or_shapes, (str, os.PathLike)):
            root_shp = _gemcad_load_step_cached(step_path_or_shapes, as_ocp=True)
            exp = TopExp_Explorer(root_shp, TopAbs_SOLID)
            while exp.More():
              solids.append(exp.Current())
              exp.Next()
          else:
            for item in step_path_or_shapes:
              w = getattr(item, "wrapped", item)
              solids.append(w)
          if solid_indices is not None:
            idx_set = set(int(i) for i in solid_indices)
            indexed = [(i, s) for i, s in enumerate(solids) if i in idx_set]
          else:
            indexed = list(enumerate(solids))
          bboxes = []
          for idx_s, s_obj in indexed:
            bb = Bnd_Box()
            BRepBndLib.Add_s(s_obj, bb)
            try:
              x0, y0, z0, x1, y1, z1 = bb.Get()
            except (TypeError, AttributeError):
              cmin, cmax = bb.CornerMin(), bb.CornerMax()
              x0, y0, z0 = float(cmin.X()), float(cmin.Y()), float(cmin.Z())
              x1, y1, z1 = float(cmax.X()), float(cmax.Y()), float(cmax.Z())
            bboxes.append((idx_s, s_obj, (x0, y0, z0, x1, y1, z1)))
          margin = float(aabb_margin_mm)
          candidates = []
          for a_pos in range(len(bboxes)):
            ia, sa, ba = bboxes[a_pos]
            for b_pos in range(a_pos + 1, len(bboxes)):
              ib, sb, bb_b = bboxes[b_pos]
              if (
                  ba[3] + margin < bb_b[0]
                  or bb_b[3] + margin < ba[0]
                  or ba[4] + margin < bb_b[1]
                  or bb_b[4] + margin < ba[1]
                  or ba[5] + margin < bb_b[2]
                  or bb_b[5] + margin < ba[2]
              ):
                continue
              dx = max(0.0, max(ba[0] - bb_b[3], bb_b[0] - ba[3]))
              dy = max(0.0, max(ba[1] - bb_b[4], bb_b[1] - ba[4]))
              dz = max(0.0, max(ba[2] - bb_b[5], bb_b[2] - ba[5]))
              aabb_lb = (dx * dx + dy * dy + dz * dz) ** 0.5
              candidates.append((aabb_lb, ia, ib, sa, sb))
          candidates.sort(key=lambda t: t[0])
          results = []
          for _lb, ia, ib, sa, sb in candidates[: int(max_pairs)]:
            dist_op = BRepExtrema_DistShapeShape(sa, sb)
            if not dist_op.IsDone() or dist_op.NbSolution() <= 0:
              continue
            d_val = round(float(dist_op.Value()), 6)
            p1 = dist_op.PointOnShape1(1)
            p2 = dist_op.PointOnShape2(1)
            results.append({{
                "solid_a": ia,
                "solid_b": ib,
                "distance_mm": d_val,
                "colliding": d_val <= 1e-4,
                "point_a": [round(p1.X(), 4), round(p1.Y(), 4), round(p1.Z(), 4)],
                "point_b": [round(p2.X(), 4), round(p2.Y(), 4), round(p2.Z(), 4)],
            }})
          results.sort(key=lambda r: (r["distance_mm"], r["solid_a"], r["solid_b"]))
          return results

        ns["gemcad_load_step_cached"] = _gemcad_load_step_cached
        ns["gemcad_exact_clearance"] = _gemcad_exact_clearance
        # CadQuery 2.8+ unconditionally imports OCP.IVtkOCC.IVtkOCC_Shape /
        # IVtkOCC_ShapeMesher and OCP.IVtkVTK.IVtkVTK_ShapeData at module load
        # time even when only headless B-Rep/STEP/STL APIs are used. On Linux
        # Python 3.13 venvs without VTK, OCP.IVtkOCC loads empty and crashes
        # `import cadquery` with ImportError. Inject minimal display-only stubs
        # strictly when those VTK classes are missing.
        try:
          import importlib as _imp_ivtk
          _ivtk_occ = _imp_ivtk.import_module("OCP.IVtkOCC")
          if not hasattr(_ivtk_occ, "IVtkOCC_Shape"):
            class _GemCadHeadlessIVtkStub:
              def __init__(self, *args, **kwargs):
                raise RuntimeError(
                    "VTK display export (toVtkPolyData) requires `vtk` in the"
                    " CAD venv; headless B-Rep/STEP/STL modeling works without"
                    " it."
                )
            setattr(_ivtk_occ, "IVtkOCC_Shape", _GemCadHeadlessIVtkStub)
            if not hasattr(_ivtk_occ, "IVtkOCC_ShapeMesher"):
              setattr(_ivtk_occ, "IVtkOCC_ShapeMesher", _GemCadHeadlessIVtkStub)
          try:
            _ivtk_vtk = _imp_ivtk.import_module("OCP.IVtkVTK")
          except Exception:
            import types as _types_ivtk
            _ivtk_vtk = _types_ivtk.ModuleType("OCP.IVtkVTK")
            sys.modules["OCP.IVtkVTK"] = _ivtk_vtk
          if not hasattr(_ivtk_vtk, "IVtkVTK_ShapeData"):
            class _GemCadHeadlessIVtkDataStub:
              def __init__(self, *args, **kwargs):
                raise RuntimeError(
                    "VTK display export (toVtkPolyData) requires `vtk` in the"
                    " CAD venv; headless B-Rep/STEP/STL modeling works without"
                    " it."
                )
            setattr(_ivtk_vtk, "IVtkVTK_ShapeData", _GemCadHeadlessIVtkDataStub)
        except Exception:
          pass
        _prepopulated_vals = dict(ns)
        user_code = {python_code!r}
        _mark_phase("user_code")
        _tp = time.monotonic()
        class _GemCadStdoutTap:
          _MAX_CAPTURED_CHARS = 8192
          def __init__(self, wrapped_out):
            self._wrapped = wrapped_out
            self.non_vtk_chars = 0
            self.captured_chars = 0
            self._captured = []
            self._captured_len = 0
          def _capture(self, text):
            self.captured_chars += len(text)
            self._captured.append(text)
            self._captured_len += len(text)
            while (
                self._captured_len > self._MAX_CAPTURED_CHARS
                and len(self._captured) > 1
            ):
              self._captured_len -= len(self._captured.pop(0))
          def captured_tail(self):
            return "".join(self._captured)[-self._MAX_CAPTURED_CHARS:]
          def write(self, data):
            if isinstance(data, str):
              kept_parts = []
              for _ln in data.splitlines(keepends=True):
                _s = _ln.strip()
                if _s.lower() == "vtk not installed":
                  continue
                if _s:
                  self.non_vtk_chars += len(_s)
                kept_parts.append(_ln)
              if not kept_parts:
                return len(data)
              filtered = "".join(kept_parts)
              self._capture(filtered)
              self._wrapped.write(filtered)
              return len(data)
            return self._wrapped.write(data)
          def flush(self):
            return self._wrapped.flush()
          def __getattr__(self, name):
            return getattr(self._wrapped, name)
        _orig_stdout = sys.stdout
        _stdout_tap = _GemCadStdoutTap(_orig_stdout)
        sys.stdout = _stdout_tap
        _user_code_filename = {user_code_filename!r}
        try:
          exec(compile(user_code, _user_code_filename, "exec"), ns)
        except IndexError:
          _geom_diags = _collect_geometry_diagnostics(ns, _prepopulated_vals)
          _write_driver_error({{
              "error_code": "empty_selector_index_error",
              "error_type": "IndexError",
              "selector_diagnostics": _geom_diags,
              "geometry_diagnostics": _geom_diags,
              "warnings": _gemcad_warnings,
          }})
          if _geom_diags:
            print(
                "Selector diagnostics: " + "; ".join(d["summary"] for d in _geom_diags),
                file=sys.stderr,
            )
          raise
        except Exception as _user_exc:
          _exc_low = f"{{type(_user_exc).__name__}}: {{_user_exc}}".lower()
          _exc_mod = str(getattr(type(_user_exc), "__module__", "") or "")
          _tb_frames = traceback.extract_tb(_user_exc.__traceback__)
          _user_start = next(
              (
                  _idx
                  for _idx, _fr in enumerate(_tb_frames)
                  if _fr.filename == _user_code_filename
              ),
              len(_tb_frames),
          )
          _user_lines = user_code.splitlines()
          _last_user_line = ""
          _lib_func_names = []
          _lib_lines = []
          for _fr in _tb_frames[_user_start:]:
            if _fr.filename == _user_code_filename:
              if _fr.lineno and 1 <= _fr.lineno <= len(_user_lines):
                _last_user_line = _user_lines[_fr.lineno - 1].lower()
            else:
              _lib_func_names.append(str(_fr.name or "").lower())
              _lib_lines.append(str(_fr.line or "").lower())

          def _has_fillet_chamfer_call(_src_line):
            _code_only = _src_line.split("#", 1)[0].replace(" ", "")
            return any(
                _tok + "(" in _code_only for _tok in ("fillet", "chamfer")
            )

          _is_occt_not_done = any(
              _tok in _exc_low for _tok in ("stdfail_notdone", "brep_api")
          )
          _is_name_or_attr_err = isinstance(
              _user_exc, (NameError, AttributeError, ImportError)
          )
          _is_fillet_or_chamfer = (
              not _is_name_or_attr_err
              and any(_tok in _exc_low for _tok in ("fillet", "chamfer"))
          ) or (
              _is_occt_not_done
              and (
                  _has_fillet_chamfer_call(_last_user_line)
                  or any(_has_fillet_chamfer_call(_ln) for _ln in _lib_lines)
                  or any(
                      ("fillet" in _nm or "chamfer" in _nm)
                      for _nm in _lib_func_names
                  )
              )
          )
          _rt_introspection = _run_runtime_introspection(
              _user_exc, ns, user_code
          )
          if isinstance(_user_exc, AssertionError):
            _geom_diags = _collect_geometry_diagnostics(ns, _prepopulated_vals)
            _err_rec = {{
                "error_code": "assertion_failed",
                "error_type": "AssertionError",
                "geometry_diagnostics": _geom_diags,
                "selector_diagnostics": _geom_diags,
                "warnings": _gemcad_warnings,
            }}
            if _rt_introspection:
              _err_rec["runtime_introspection"] = _rt_introspection
            _write_driver_error(_err_rec)
          elif _is_fillet_or_chamfer:
            _geom_diags = _collect_geometry_diagnostics(ns, _prepopulated_vals)
            _err_rec = {{
                "error_code": "fillet_or_chamfer_failed",
                "error_type": type(_user_exc).__name__,
                "geometry_diagnostics": _geom_diags,
                "selector_diagnostics": _geom_diags,
                "warnings": _gemcad_warnings,
            }}
            if _rt_introspection:
              _err_rec["runtime_introspection"] = _rt_introspection
            _write_driver_error(_err_rec)
            if _geom_diags:
              print(
                  "Geometry diagnostics: " + "; ".join(d["summary"] for d in _geom_diags),
                  file=sys.stderr,
              )
          elif not isinstance(_user_exc, ImportError) and (
              _is_occt_not_done
              or _exc_mod.startswith("OCP.")
              or "standard_" in _exc_low
          ):
            _geom_diags = _collect_geometry_diagnostics(ns, _prepopulated_vals)
            _err_rec = {{
                "error_code": "geometry_kernel_error",
                "error_type": type(_user_exc).__name__,
                "geometry_diagnostics": _geom_diags,
                "selector_diagnostics": _geom_diags,
                "warnings": _gemcad_warnings,
            }}
            if _rt_introspection:
              _err_rec["runtime_introspection"] = _rt_introspection
            _write_driver_error(_err_rec)
            if _geom_diags:
              print(
                  "Geometry diagnostics: " + "; ".join(d["summary"] for d in _geom_diags),
                  file=sys.stderr,
              )
          elif _rt_introspection:
            _write_driver_error({{
                "error_code": "runtime_api_error",
                "error_type": type(_user_exc).__name__,
                "runtime_introspection": _rt_introspection,
                "warnings": _gemcad_warnings,
            }})
          raise
        finally:
          sys.stdout = _orig_stdout
        _timings["user_code_s"] = round(time.monotonic() - _tp, 3)

        _skip_export_flag = {eff_skip_export!r}
        _allow_inspection_no_result = {allow_inspection_no_result!r}
        _explicit_step_requested = bool({bool(output_step_path) or (bool(export_step_name) and export_step_name != "cq_model.step")!r})
        _explicit_none_result = ("result" in ns and ns["result"] is None)
        _auto_inferred_inspection = bool(
            _allow_inspection_no_result
            and not _explicit_step_requested
            and "result" not in ns
            and "part" not in ns
            and _stdout_tap.non_vtk_chars > 0
        )
        _inspection_only_run = (
            _skip_export_flag
            or (_allow_inspection_no_result and _explicit_none_result)
            or _auto_inferred_inspection
        )
        if _auto_inferred_inspection and not _skip_export_flag:
          _gemcad_warnings.append(
              "Auto-inferred inspection_only mode (skip_export=True) because"
              " export_stl/render_views/interference_audit were disabled,"
              " no export_step_name or `result`/`part` was set, and script"
              " printed analysis output to stdout."
          )

        target = None
        if not _inspection_only_run:
          for key in ("result", "part", "model", "shape", "assembly", "wp"):
            if key in ns and ns[key] is not None:
              target = ns[key]
              break

          if target is None:
            for key_cand, val in reversed(list(ns.items())):
              if key_cand in _prepopulated_vals and val is _prepopulated_vals[key_cand]:
                continue
              if isinstance(val, type):
                continue
              cls_name = type(val).__name__
              if cls_name in (
                  "Workplane",
                  "Shape",
                  "Solid",
                  "Compound",
                  "Part",
                  "BuildPart",
                  "BuildSketch",
                  "ShapeList",
                  "Assembly",
                  "TopoDS_Shape",
                  "TopoDS_Solid",
                  "TopoDS_Compound",
                  "TopoDS_Shell",
                  "TopoDS_Face",
              ):
                target = val
                break

          if target is None:
            if _allow_inspection_no_result:
              _inspection_only_run = True
            elif not _explicit_step_requested and _stdout_tap.non_vtk_chars > 0:
              _inspection_only_run = True
              _gemcad_warnings.append(
                  "No `result`/`part` geometry was assigned, but script wrote"
                  " analysis output to stdout; completed in inspection_only"
                  " mode without STEP/STL export (pass skip_export=True for"
                  " explicit read-only scripts)."
              )
            else:
              raise RuntimeError("Script must assign `result` or `part` to a CadQuery/Build123d object.")

        def _heal_ocp_shape_if_needed(
            wrapped_shape, solid_count=0, face_count=None
        ):
          if (
              wrapped_shape is None
              or solid_count > {int(_MAX_IS_VALID_SOLIDS)}
              or (
                  face_count is not None
                  and face_count > {int(_MAX_IS_VALID_FACES)}
              )
              or (_soft_deadline - time.monotonic()) < 12.0
          ):
            return wrapped_shape, False, None
          try:
            from OCP.BRepCheck import BRepCheck_Analyzer
            from OCP.ShapeFix import ShapeFix_Shape
            from OCP.GProp import GProp_GProps
            from OCP.BRepGProp import BRepGProp
            if BRepCheck_Analyzer(wrapped_shape).IsValid():
              return wrapped_shape, False, True
            p0 = GProp_GProps()
            BRepGProp.VolumeProperties_s(wrapped_shape, p0)
            v0 = abs(float(p0.Mass()))
            sfs = ShapeFix_Shape(wrapped_shape)
            sfs.SetPrecision(1e-3)
            sfs.SetMinTolerance(1e-5)
            sfs.SetMaxTolerance(0.05)
            sfs.Perform()
            healed = sfs.Shape()
            is_val = bool(BRepCheck_Analyzer(healed).IsValid())
            p1 = GProp_GProps()
            BRepGProp.VolumeProperties_s(healed, p1)
            v1 = abs(float(p1.Mass()))
            if is_val and (v0 <= 1e-6 or abs(v1 - v0) / max(v0, 1e-6) < 0.02):
              return healed, True, True
            return wrapped_shape, False, is_val
          except Exception:
            return wrapped_shape, False, None

        exec({ASSEMBLY_CONTACT_AUDIT_SRC!r}, globals())
        _declared_interferences = {declared_specs!r}
        _enclosure_solid_indices = {parsed_enclosure_indices!r}
        contact_tol = float({eff_contact_tol_mm3!r})

        def _inspect_constraints_and_solids(target_obj, wrapped_shape, ns_dict):
          solids_info = []
          try:
            from OCP.Bnd import Bnd_Box
            from OCP.BRepBndLib import BRepBndLib
            from OCP.BRepGProp import BRepGProp
            from OCP.GProp import GProp_GProps
            from OCP.TopAbs import TopAbs_SOLID
            from OCP.TopExp import TopExp_Explorer

            exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
            idx = 0
            while exp.More():
              s_obj = exp.Current()
              if idx < 64:
                box = Bnd_Box()
                BRepBndLib.Add_s(s_obj, box)
                try:
                  x0, y0, z0, x1, y1, z1 = box.Get()
                except (TypeError, AttributeError):
                  cmin, cmax = box.CornerMin(), box.CornerMax()
                  x0, y0, z0 = float(cmin.X()), float(cmin.Y()), float(cmin.Z())
                  x1, y1, z1 = float(cmax.X()), float(cmax.Y()), float(cmax.Z())
                gp = GProp_GProps()
                BRepGProp.VolumeProperties_s(s_obj, gp)
                solids_info.append({{
                    "index": idx,
                    "volume_mm3": round(abs(float(gp.Mass())), 4),
                    "bbox_min_mm": [round(x0, 3), round(y0, 3), round(z0, 3)],
                    "bbox_max_mm": [round(x1, 3), round(y1, 3), round(z1, 3)],
                }})
              idx += 1
              exp.Next()
          except Exception:
            idx = 0

          joints_found = []
          connected_pairs = []
          named_part_labels = []
          seen_objs = set()

          def _scan_joints(obj, fallback_name=""):
            if obj is None or id(obj) in seen_objs:
              return
            seen_objs.add(id(obj))
            raw_lbl = str(getattr(obj, "label", "") or getattr(obj, "name", "") or "").strip()
            if raw_lbl:
              named_part_labels.append(raw_lbl)
            j_map = getattr(obj, "joints", None)
            p_label = str(raw_lbl or fallback_name or type(obj).__name__)
            if isinstance(j_map, dict):
              for j_key, j_obj in j_map.items():
                conn = getattr(j_obj, "connected_to", None)
                conn_parent = getattr(conn, "parent", None) if conn is not None else None
                conn_parent_label = str(getattr(conn_parent, "label", "") or (type(conn_parent).__name__ if conn_parent else ""))
                conn_label = str(getattr(conn, "label", "") or "")
                loc_xyz = None
                try:
                  jloc = getattr(j_obj, "location", None)
                  pos = getattr(jloc, "position", None)
                  if pos is not None:
                    loc_xyz = [round(float(pos.X), 3), round(float(pos.Y), 3), round(float(pos.Z), 3)]
                except Exception:
                  loc_xyz = None
                entry = {{
                    "label": str(getattr(j_obj, "label", "") or j_key),
                    "joint_type": type(j_obj).__name__,
                    "parent_label": p_label,
                    "location_mm": loc_xyz,
                    "connected": conn is not None,
                    "connected_to_label": conn_label,
                    "connected_to_parent": conn_parent_label,
                }}
                joints_found.append(entry)
                if conn is not None:
                  connected_pairs.append({{
                      "from": f"{{p_label}}.{{entry['label']}}",
                      "to": f"{{conn_parent_label}}.{{conn_label}}",
                      "joint_type": entry["joint_type"],
                  }})
            obj_map = getattr(obj, "objects", None)
            if isinstance(obj_map, dict):
              for obj_k, obj_v in obj_map.items():
                if str(obj_k).strip():
                  named_part_labels.append(str(obj_k).strip())
                _scan_joints(obj_v, str(obj_k))
            children = getattr(obj, "children", None)
            if isinstance(children, (list, tuple)):
              for ch_idx, ch in enumerate(children):
                _scan_joints(ch, f"{{p_label}}[{{ch_idx}}]")

          _scan_joints(target_obj, "target")
          for k_ns, v_ns in ns_dict.items():
            if not str(k_ns).startswith("_") and hasattr(v_ns, "joints"):
              _scan_joints(v_ns, str(k_ns))

          cq_constraints = []
          raw_constraints = getattr(target_obj, "constraints", None)
          if isinstance(raw_constraints, (list, tuple)):
            for c_item in raw_constraints[:64]:
              cq_constraints.append(str(c_item))

          return {{
              "total_solids": idx if solids_info or idx else len(solids_info),
              "solids_summary": solids_info,
              "named_part_labels": list(dict.fromkeys(named_part_labels))[:128],
              "joints_defined_count": len(joints_found),
              "connected_joint_pairs_count": len(connected_pairs),
              "joints": joints_found[:64],
              "connected_joint_pairs": connected_pairs[:64],
              "cadquery_constraints_count": len(cq_constraints),
              "cadquery_constraints": cq_constraints,
          }}

        def _export_section_stl_if_requested(wrapped_shape, plane_spec, offset_mm, out_stl_path):
          if not plane_spec or not out_stl_path:
            return False
          try:
            from OCP.BRep import BRep_Builder
            from OCP.Bnd import Bnd_Box
            from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
            from OCP.BRepBndLib import BRepBndLib
            from OCP.BRepMesh import BRepMesh_IncrementalMesh
            from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
            from OCP.gp import gp_Pnt
            from OCP.StlAPI import StlAPI_Writer
            from OCP.TopAbs import TopAbs_SOLID
            from OCP.TopExp import TopExp_Explorer
            from OCP.TopoDS import TopoDS_Compound

            box = Bnd_Box()
            BRepBndLib.Add_s(wrapped_shape, box)
            try:
              xmin, ymin, zmin, xmax, ymax, zmax = box.Get()
            except (TypeError, AttributeError):
              cmin, cmax = box.CornerMin(), box.CornerMax()
              xmin, ymin, zmin = float(cmin.X()), float(cmin.Y()), float(cmin.Z())
              xmax, ymax, zmax = float(cmax.X()), float(cmax.Y()), float(cmax.Z())
            cx = 0.5 * (xmin + xmax)
            cy = 0.5 * (ymin + ymax)
            cz = 0.5 * (zmin + zmax)
            pad = max(10.0, 0.25 * max(xmax - xmin, ymax - ymin, zmax - zmin))

            if plane_spec in ("y", "xz"):
              cbox = BRepPrimAPI_MakeBox(
                  gp_Pnt(xmin - pad, ymin - pad, zmin - pad),
                  gp_Pnt(xmax + pad, cy + offset_mm, zmax + pad),
              ).Shape()
            elif plane_spec in ("x", "yz"):
              cbox = BRepPrimAPI_MakeBox(
                  gp_Pnt(cx + offset_mm, ymin - pad, zmin - pad),
                  gp_Pnt(xmax + pad, ymax + pad, zmax + pad),
              ).Shape()
            elif plane_spec in ("z", "xy"):
              cbox = BRepPrimAPI_MakeBox(
                  gp_Pnt(xmin - pad, ymin - pad, cz + offset_mm),
                  gp_Pnt(xmax + pad, ymax + pad, zmax + pad),
              ).Shape()
            else:
              # "quarter" / "cutaway": remove the (+X, -Y) front-right octant facing isometric/front cameras.
              cbox = BRepPrimAPI_MakeBox(
                  gp_Pnt(cx + offset_mm, ymin - pad, zmin - pad),
                  gp_Pnt(xmax + pad, cy - offset_mm, zmax + pad),
              ).Shape()

            comp = TopoDS_Compound()
            b_builder = BRep_Builder()
            b_builder.MakeCompound(comp)

            exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
            cut_count = 0
            while exp.More():
              cut_op = BRepAlgoAPI_Cut(exp.Current(), cbox)
              if cut_op.IsDone() and not cut_op.Shape().IsNull():
                b_builder.Add(comp, cut_op.Shape())
                cut_count += 1
              exp.Next()
            if cut_count == 0:
              cut_op = BRepAlgoAPI_Cut(wrapped_shape, cbox)
              if cut_op.IsDone() and not cut_op.Shape().IsNull():
                comp = cut_op.Shape()
                cut_count = 1
            if cut_count == 0:
              return False
            BRepMesh_IncrementalMesh(comp, 0.05, False, 0.25, True)
            writer = StlAPI_Writer()
            if hasattr(writer, "ASCIIMode"):
              writer.ASCIIMode = False
            elif hasattr(writer, "SetASCIIMode"):
              writer.SetASCIIMode(False)
            return bool(writer.Write(comp, out_stl_path))
          except Exception:
            return False

        def _compute_solid_deflection(solid_diag_mm, base_lin_def, explicit_deflection=None, preview_only=False):
          if explicit_deflection is not None:
            return float(explicit_deflection)
          base = float(base_lin_def)
          diag = max(0.0, float(solid_diag_mm))
          scale_threshold_mm = 250.0 if preview_only else 500.0
          if diag <= scale_threshold_mm:
            return base
          return min(0.5, max(base, diag / 2500.0))

        def _shape_bbox_diag(ocp_shape):
          try:
            from OCP.Bnd import Bnd_Box
            from OCP.BRepBndLib import BRepBndLib
            box = Bnd_Box()
            BRepBndLib.Add_s(ocp_shape, box)
            try:
              x0, y0, z0, x1, y1, z1 = box.Get()
            except (TypeError, AttributeError):
              cmin, cmax = box.CornerMin(), box.CornerMax()
              x0, y0, z0 = float(cmin.X()), float(cmin.Y()), float(cmin.Z())
              x1, y1, z1 = float(cmax.X()), float(cmax.Y()), float(cmax.Z())
            return ((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2) ** 0.5
          except Exception:
            return 0.0

        def _count_shape_faces(wrapped_shape, high_level_shape=None):
          if high_level_shape is not None:
            for _attr in ("faces", "Faces"):
              _fn = getattr(high_level_shape, _attr, None)
              if callable(_fn):
                try:
                  return len(_fn())
                except Exception:
                  pass
          try:
            from OCP.TopAbs import TopAbs_FACE
            from OCP.TopExp import TopExp_Explorer
            exp = TopExp_Explorer(wrapped_shape, TopAbs_FACE)
            cnt = 0
            while exp.More():
              cnt += 1
              exp.Next()
            return cnt
          except Exception:
            return 0

        def _bounded_brep_is_valid(
            wrapped_shape,
            hl_shape,
            _solid_count,
            brep_valid,
            validity_attr="is_valid",
            precounted_faces=None,
        ):
          if brep_valid is not None:
            return bool(brep_valid), ""
          _val_rem_s = _soft_deadline - time.monotonic()
          if _solid_count > {int(_MAX_IS_VALID_SOLIDS)}:
            _msg = (
                f"Skipped BRepCheck_Analyzer on large assembly ({{_solid_count}}"
                f" solids > {int(_MAX_IS_VALID_SOLIDS)}) to avoid metrology timeouts."
            )
            _gemcad_warnings.append(_msg)
            return None, _msg
          _face_cnt = (
              precounted_faces
              if precounted_faces is not None
              else _count_shape_faces(wrapped_shape, hl_shape)
          )
          if _face_cnt > {int(_MAX_IS_VALID_FACES)}:
            _msg = (
                f"Skipped BRepCheck_Analyzer on complex B-Rep ({{_face_cnt}}"
                f" faces > {int(_MAX_IS_VALID_FACES)}) to avoid metrology timeouts."
            )
            _gemcad_warnings.append(_msg)
            return None, _msg
          if _val_rem_s < 12.0:
            _msg = (
                f"Skipped BRepCheck_Analyzer to stay inside tool watchdog"
                f" (remaining_budget_s={{round(max(0.0, _val_rem_s), 1)}}s < 12.0s)."
            )
            _gemcad_warnings.append(_msg)
            return None, _msg
          if 2 <= _solid_count <= {int(_MAX_IS_VALID_SOLIDS)} and wrapped_shape is not None:
            try:
              from OCP.BRepCheck import BRepCheck_Analyzer
              from OCP.TopAbs import TopAbs_SOLID
              from OCP.TopExp import TopExp_Explorer
              _exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
              _checked_any = False
              while _exp.More():
                if time.monotonic() >= _soft_deadline:
                  _msg = (
                      "Stopped BRepCheck_Analyzer mid-assembly to stay inside"
                      " tool watchdog."
                  )
                  _gemcad_warnings.append(_msg)
                  return None, _msg
                _checked_any = True
                if not bool(BRepCheck_Analyzer(_exp.Current()).IsValid()):
                  return False, ""
                _exp.Next()
              if _checked_any:
                return True, ""
            except Exception:
              pass
          try:
            _attr = getattr(hl_shape, validity_attr, False)
            _raw = bool(_attr() if callable(_attr) else _attr)
          except Exception:
            _raw = False
          return bool(_raw), ""

        def _export_parallel_occt_stl(
            wrapped_shape,
            out_stl_path,
            lin_def=0.03,
            ang_def=0.2,
            explicit_deflection=None,
            preview_only=False,
            track_per_solid_triangles=False,
        ):
          import struct as _st_mod
          from OCP.BRepMesh import BRepMesh_IncrementalMesh
          from OCP.StlAPI import StlAPI_Writer
          from OCP.TopAbs import TopAbs_FACE, TopAbs_SHELL, TopAbs_SOLID
          from OCP.TopExp import TopExp_Explorer

          solid_objs = []
          exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
          while exp.More():
            solid_objs.append(exp.Current())
            exp.Next()

          if explicit_deflection is not None:
            BRepMesh_IncrementalMesh(wrapped_shape, float(explicit_deflection), False, ang_def, True)
          elif solid_objs:
            for s_obj in solid_objs:
              s_def = _compute_solid_deflection(
                  _shape_bbox_diag(s_obj),
                  lin_def,
                  preview_only=preview_only,
              )
              BRepMesh_IncrementalMesh(s_obj, s_def, False, ang_def, True)
            for _top_abs, _avoid_abs in (
                (TopAbs_SHELL, TopAbs_SOLID),
                (TopAbs_FACE, TopAbs_SHELL),
            ):
              free_exp = TopExp_Explorer(wrapped_shape, _top_abs, _avoid_abs)
              while free_exp.More():
                f_obj = free_exp.Current()
                f_def = _compute_solid_deflection(
                    _shape_bbox_diag(f_obj),
                    lin_def,
                    preview_only=preview_only,
                )
                BRepMesh_IncrementalMesh(f_obj, f_def, False, ang_def, True)
                free_exp.Next()
          else:
            s_def = _compute_solid_deflection(
                _shape_bbox_diag(wrapped_shape),
                lin_def,
                preview_only=preview_only,
            )
            BRepMesh_IncrementalMesh(wrapped_shape, s_def, False, ang_def, True)

          writer = StlAPI_Writer()
          if hasattr(writer, "ASCIIMode"):
            writer.ASCIIMode = False
          elif hasattr(writer, "SetASCIIMode"):
            writer.SetASCIIMode(False)

          has_free_geom = False
          if solid_objs and track_per_solid_triangles and len(solid_objs) <= 64:
            for _top_abs, _avoid_abs in (
                (TopAbs_SHELL, TopAbs_SOLID),
                (TopAbs_FACE, TopAbs_SHELL),
            ):
              if TopExp_Explorer(wrapped_shape, _top_abs, _avoid_abs).More():
                has_free_geom = True
                break
          if (
              track_per_solid_triangles
              and solid_objs
              and len(solid_objs) <= 64
              and not has_free_geom
          ):
            facet_chunks = []
            tri_counts = []
            per_solid_ok = True
            for s_idx, s_obj in enumerate(solid_objs):
              tmp_p = f"{{out_stl_path}}.s{{s_idx}}.tmp.stl"
              try:
                ok_s = bool(writer.Write(s_obj, tmp_p))
                if not ok_s or not os.path.isfile(tmp_p):
                  per_solid_ok = False
                  break
                raw_b = open(tmp_p, "rb").read()
                if len(raw_b) < 84:
                  per_solid_ok = False
                  break
                n_t = _st_mod.unpack_from("<I", raw_b, 80)[0]
                if len(raw_b) != 84 + n_t * 50:
                  per_solid_ok = False
                  break
                facet_chunks.append(raw_b[84:])
                tri_counts.append(int(n_t))
              except Exception:
                per_solid_ok = False
                break
              finally:
                try:
                  if os.path.exists(tmp_p):
                    os.remove(tmp_p)
                except OSError:
                  pass
            if per_solid_ok and sum(tri_counts) > 0:
              hdr = b"GemCAD Per-Solid Color-Indexed Binary STL".ljust(80, b"\\x00")
              with open(out_stl_path, "wb") as out_f:
                out_f.write(hdr)
                out_f.write(_st_mod.pack("<I", sum(tri_counts)))
                for ch in facet_chunks:
                  out_f.write(ch)
              return True, tri_counts
          ok_all = bool(writer.Write(wrapped_shape, out_stl_path))
          return ok_all, []

        def _extract_color_rgb_255(raw_col):
          if raw_col is None:
            return None
          vals = None
          if isinstance(raw_col, (list, tuple)) and len(raw_col) >= 3:
            vals = list(raw_col[:3])
          elif hasattr(raw_col, "to_tuple") and callable(raw_col.to_tuple):
            try:
              tup = raw_col.to_tuple()
              if isinstance(tup, (list, tuple)) and len(tup) >= 3:
                vals = list(tup[:3])
            except Exception:
              vals = None
          elif hasattr(raw_col, "wrapped"):
            w = getattr(raw_col, "wrapped", None)
            if w is not None:
              if hasattr(w, "GetRGB") and callable(w.GetRGB):
                try:
                  w = w.GetRGB()
                except Exception:
                  pass
              if all(callable(getattr(w, _fn, None)) for _fn in ("Red", "Green", "Blue")):
                try:
                  vals = [float(w.Red()), float(w.Green()), float(w.Blue())]
                except Exception:
                  vals = None
          if not vals or len(vals) < 3:
            return None
          try:
            nums = [float(v) for v in vals[:3]]
          except Exception:
            return None
          all_ints = all(isinstance(v, int) and not isinstance(v, bool) for v in vals[:3])
          if not all_ints and max(nums) <= 1.0 and min(nums) >= 0.0:
            nums = [x * 255.0 for x in nums]
          return [max(0, min(255, int(round(x)))) for x in nums]

        def _extract_solid_colors_for_render(target_obj, high_shape, step_file_path, enabled):
          if not enabled:
            return []
          colors_out = []
          seen_ids = set()

          def _walk_colors(obj, inherited_rgb=None):
            if obj is None or id(obj) in seen_ids:
              return
            seen_ids.add(id(obj))
            own_rgb = _extract_color_rgb_255(getattr(obj, "color", None))
            eff_rgb = own_rgb if own_rgb is not None else inherited_rgb
            obj_map = getattr(obj, "objects", None)
            if isinstance(obj_map, dict) and obj_map:
              for k_nm, v_item in obj_map.items():
                v_col = _extract_color_rgb_255(getattr(v_item, "color", None))
                v_rgb = v_col if v_col is not None else eff_rgb
                v_obj = getattr(v_item, "obj", v_item)
                _walk_colors(v_obj, v_rgb)
              return
            ch = getattr(obj, "children", None)
            if isinstance(ch, (list, tuple)) and ch:
              for c_item in ch:
                _walk_colors(c_item, eff_rgb)
              return
            lbl = str(getattr(obj, "label", "") or getattr(obj, "name", "") or "").strip()
            s_fn = getattr(obj, "solids", None) or getattr(obj, "Solids", None)
            n_sol = 1
            if callable(s_fn):
              try:
                n_sol = max(1, len(s_fn()))
              except Exception:
                n_sol = 1
            for _ in range(n_sol):
              colors_out.append({{
                  "index": len(colors_out),
                  "label": lbl or f"Solid_{{len(colors_out) + 1}}",
                  "rgb": list(eff_rgb) if eff_rgb is not None else None,
                  "source": "shape_color" if eff_rgb is not None else "none",
              }})

          _walk_colors(target_obj)
          if not any(c.get("rgb") for c in colors_out) and high_shape is not target_obj:
            colors_out = []
            seen_ids.clear()
            _walk_colors(high_shape)

          if (not colors_out or not any(c.get("rgb") for c in colors_out)) and step_file_path and os.path.isfile(step_file_path):
            try:
              from OCP.STEPCAFControl import STEPCAFControl_Reader
              from OCP.TDocStd import TDocStd_Document
              from OCP.TCollection import TCollection_ExtendedString
              from OCP.XCAFApp import XCAFApp_Application
              from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ColorGen, XCAFDoc_ColorSurf, XCAFDoc_ColorCurv
              from OCP.TDF import TDF_LabelSequence
              from OCP.Quantity import Quantity_Color
              from OCP.TopExp import TopExp_Explorer
              from OCP.TopAbs import TopAbs_SOLID, TopAbs_FACE
              from OCP.IFSelect import IFSelect_RetDone
              _app = XCAFApp_Application.GetApplication_s()
              _doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
              _app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), _doc)
              _rdr = STEPCAFControl_Reader()
              _rdr.SetColorMode(True)
              _rdr.SetNameMode(True)
              if _rdr.ReadFile(step_file_path) == IFSelect_RetDone and _rdr.Transfer(_doc):
                _st = XCAFDoc_DocumentTool.ShapeTool_s(_doc.Main())
                _ct = XCAFDoc_DocumentTool.ColorTool_s(_doc.Main())
                _fl = TDF_LabelSequence()
                _st.GetFreeShapes(_fl)
                xcaf_list = []
                for _i in range(1, _fl.Length() + 1):
                  _rshp = _st.GetShape_s(_fl.Value(_i))
                  _exp = TopExp_Explorer(_rshp, TopAbs_SOLID)
                  while _exp.More():
                    _s_cur = _exp.Current()
                    _rgb = None
                    _q = Quantity_Color()
                    for _ct_enum in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
                      if _ct.GetColor(_s_cur, _ct_enum, _q):
                        _rgb = [max(0, min(255, int(round(_q.Red() * 255.0)))), max(0, min(255, int(round(_q.Green() * 255.0)))), max(0, min(255, int(round(_q.Blue() * 255.0))))]
                        break
                    if _rgb is None:
                      _fexp = TopExp_Explorer(_s_cur, TopAbs_FACE)
                      if _fexp.More():
                        for _ct_enum in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
                          if _ct.GetColor(_fexp.Current(), _ct_enum, _q):
                            _rgb = [max(0, min(255, int(round(_q.Red() * 255.0)))), max(0, min(255, int(round(_q.Green() * 255.0)))), max(0, min(255, int(round(_q.Blue() * 255.0))))]
                            break
                    xcaf_list.append({{
                        "index": len(xcaf_list),
                        "label": f"Solid_{{len(xcaf_list) + 1}}",
                        "rgb": _rgb,
                        "source": "xcaf" if _rgb is not None else "none",
                    }})
                    _exp.Next()
                if any(c.get("rgb") for c in xcaf_list):
                  colors_out = xcaf_list
            except Exception:
              pass
          return colors_out

        def _export_per_solid_stls_if_requested(
            wrapped_shape,
            stem_prefix,
            enabled,
            named_labels=(),
            fallback_shape=None,
            engine_name="build123d",
            bd_mod=None,
            cq_mod=None,
            lin_def=0.03,
            explicit_deflection=None,
            preview_only=False,
        ):
          if not enabled:
            return []
          exported = []
          used_ocp = False
          try:
            from OCP.Bnd import Bnd_Box
            from OCP.BRepBndLib import BRepBndLib
            from OCP.BRepGProp import BRepGProp
            from OCP.BRepMesh import BRepMesh_IncrementalMesh
            from OCP.GProp import GProp_GProps
            from OCP.StlAPI import StlAPI_Writer
            from OCP.TopAbs import TopAbs_SOLID
            from OCP.TopExp import TopExp_Explorer

            exp = TopExp_Explorer(wrapped_shape, TopAbs_SOLID)
            s_idx = 0
            while exp.More():
              used_ocp = True
              s_obj = exp.Current()
              out_p = f"{{stem_prefix}}_solid_{{s_idx}}.stl"
              box = Bnd_Box()
              BRepBndLib.Add_s(s_obj, box)
              try:
                x0, y0, z0, x1, y1, z1 = box.Get()
              except (TypeError, AttributeError):
                cmin, cmax = box.CornerMin(), box.CornerMax()
                x0, y0, z0 = float(cmin.X()), float(cmin.Y()), float(cmin.Z())
                x1, y1, z1 = float(cmax.X()), float(cmax.Y()), float(cmax.Z())
              s_diag = ((x1 - x0) ** 2 + (y1 - y0) ** 2 + (z1 - z0) ** 2) ** 0.5
              s_def = _compute_solid_deflection(
                  s_diag,
                  lin_def,
                  explicit_deflection=explicit_deflection,
                  preview_only=preview_only,
              )
              BRepMesh_IncrementalMesh(s_obj, s_def, False, 0.2, True)
              writer = StlAPI_Writer()
              if hasattr(writer, "ASCIIMode"):
                writer.ASCIIMode = False
              elif hasattr(writer, "SetASCIIMode"):
                writer.SetASCIIMode(False)
              ok_w = bool(writer.Write(s_obj, out_p))
              if ok_w and os.path.isfile(out_p):
                gp = GProp_GProps()
                BRepGProp.VolumeProperties_s(s_obj, gp)
                lbl = str(named_labels[s_idx]) if s_idx < len(named_labels) else ""
                exported.append({{
                    "index": s_idx,
                    "stl_path": out_p,
                    "label": lbl,
                    "volume_mm3": round(abs(float(gp.Mass())), 4),
                    "bbox_min_mm": [round(x0, 3), round(y0, 3), round(z0, 3)],
                    "bbox_max_mm": [round(x1, 3), round(y1, 3), round(z1, 3)],
                }})
              s_idx += 1
              exp.Next()
          except Exception:
            used_ocp = False

          if not used_ocp and fallback_shape is not None:
            solids_fn = getattr(fallback_shape, "solids", None) or getattr(
                fallback_shape, "Solids", None
            )
            solid_items = list(solids_fn()) if callable(solids_fn) else [fallback_shape]
            for s_idx, s_item in enumerate(solid_items):
              out_p = f"{{stem_prefix}}_solid_{{s_idx}}.stl"
              try:
                if engine_name == "cadquery" and cq_mod is not None:
                  cq_mod.exporters.export(s_item, out_p)
                elif bd_mod is not None:
                  bd_mod.export_stl(s_item, out_p)
              except Exception:
                continue
              if os.path.isfile(out_p):
                lbl = str(getattr(s_item, "label", "") or "") or (
                    str(named_labels[s_idx]) if s_idx < len(named_labels) else ""
                )
                try:
                  vol_v = round(float(s_item.Volume() if hasattr(s_item, "Volume") else s_item.volume), 4)
                except Exception:
                  vol_v = 0.0
                entry = {{
                    "index": s_idx,
                    "stl_path": out_p,
                    "label": lbl,
                    "volume_mm3": vol_v,
                }}
                try:
                  sbb = s_item.BoundingBox() if hasattr(s_item, "BoundingBox") else s_item.bounding_box()
                  if hasattr(sbb, "xmin"):
                    entry["bbox_min_mm"] = [round(float(sbb.xmin), 3), round(float(sbb.ymin), 3), round(float(sbb.zmin), 3)]
                    entry["bbox_max_mm"] = [round(float(sbb.xmax), 3), round(float(sbb.ymax), 3), round(float(sbb.zmax), 3)]
                  else:
                    entry["bbox_min_mm"] = [round(float(sbb.min.X), 3), round(float(sbb.min.Y), 3), round(float(sbb.min.Z), 3)]
                    entry["bbox_max_mm"] = [round(float(sbb.max.X), 3), round(float(sbb.max.Y), 3), round(float(sbb.max.Z), 3)]
                except Exception:
                  pass
                exported.append(entry)
          return exported

        need_stl_flag = {need_stl!r}
        render_views_flag = {eff_render_views!r}
        preserve_step_colors_flag = {bool(preserve_step_colors)!r}
        export_per_solid_stls_flag = {bool(export_per_solid_stls)!r}
        run_interference_audit_flag = {eff_run_interference_audit!r}
        _audit_budget_s = {eff_audit_budget_s!r}
        step_stem_prefix = {step_stem_prefix!r}

        def _is_shape_null(shp):
          if shp is None:
            return True
          try:
            _is_n = getattr(shp, "is_null", None)
            if callable(_is_n):
              if bool(_is_n()):
                return True
            elif isinstance(_is_n, bool) and _is_n:
              return True
          except Exception:
            pass
          try:
            _w = getattr(shp, "wrapped", None)
            if _w is not None and hasattr(_w, "IsNull") and bool(_w.IsNull()):
              return True
          except Exception:
            pass
          return False

        def _count_shape_entities(shp, method_names=("solids", "faces", "edges")):
          _cnt = 0
          _has_any = False
          for _m in method_names:
            _fn = getattr(shp, _m, None)
            if callable(_fn):
              _has_any = True
              try:
                _cnt += len(_fn())
              except Exception:
                pass
          return _cnt if _has_any else 1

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

        def _wrap_raw_topods_if_needed(obj, shape_cls):
          if obj is None or shape_cls is None or hasattr(obj, "wrapped"):
            return obj
          _tname = type(obj).__name__
          _tmod = getattr(type(obj), "__module__", "")
          if (_tname.startswith("TopoDS_") or _tmod.startswith("OCP.")) and hasattr(obj, "IsNull"):
            try:
              _cast_fn = getattr(shape_cls, "cast", None)
              if callable(_cast_fn):
                _wrapped = _cast_fn(obj)
                if _wrapped is not None:
                  return _wrapped
            except Exception:
              pass
            try:
              return shape_cls(obj)
            except Exception:
              pass
          return obj

        if _inspection_only_run:
          payload = {{
              "engine": engine,
              "inspection_only": True,
              "export_skipped": True,
          }}
        elif engine == "cadquery":
          import cadquery as cq
          if isinstance(target, cq.Assembly):
            cq_shape = target.toCompound()
          elif isinstance(target, cq.Workplane):
            cq_shape = target.val()
          else:
            cq_shape = _wrap_raw_topods_if_needed(target, getattr(cq, "Shape", None))
            if cq_shape is not target:
              target = cq_shape
              _gemcad_warnings.append(
                  "Auto-wrapped raw OCP TopoDS_Shape into cadquery.Shape before export."
              )
          if _is_shape_null(cq_shape) or _count_shape_entities(cq_shape, ("Solids", "Faces", "Edges")) == 0:
            _empty_err = (
                f"empty_or_null_shape: final CadQuery {{type(cq_shape).__name__}} is null or has 0 "
                "solids/faces/edges before STEP export."
            )
            _write_driver_error({{
                "error_code": "empty_or_null_shape",
                "error": _empty_err,
                "warnings": _gemcad_warnings,
            }})
            raise ValueError(_empty_err)
          _solid_count = len(cq_shape.Solids())
          try:
            _heal_face_count = len(cq_shape.Faces())
          except Exception:
            _heal_face_count = None
          _mark_phase("shape_heal")
          _tp = time.monotonic()
          healed_w, was_healed, brep_valid = _heal_ocp_shape_if_needed(
              getattr(cq_shape, "wrapped", None),
              solid_count=_solid_count,
              face_count=_heal_face_count,
          )
          _timings["shape_heal_s"] = round(time.monotonic() - _tp, 3)
          if was_healed:
            try:
              _cq_cast = cq.Shape.cast(healed_w)
              cq_shape = _cq_cast if _cq_cast is not None else cq.Shape(healed_w)
            except Exception:
              cq_shape = cq.Shape(healed_w)
            _solid_count = len(cq_shape.Solids())
            export_obj = cq_shape
          else:
            export_obj = target
          _mark_phase("step_export")
          _tp = time.monotonic()
          cq.exporters.export(export_obj, {step_path!r})
          _timings["step_export_s"] = round(time.monotonic() - _tp, 3)
          _solid_colors = _extract_solid_colors_for_render(
              target, cq_shape, {step_path!r}, preserve_step_colors_flag
          )
          _solid_tri_counts = []
          _svg_skipped_reason = ""
          _svg_face_count = None
          if need_stl_flag:
            _mark_phase("stl_export")
            _tp = time.monotonic()
            try:
              _stl_ok, _solid_tri_counts = _export_parallel_occt_stl(
                  cq_shape.wrapped,
                  {stl_path!r},
                  lin_def=0.03,
                  ang_def=0.2,
                  explicit_deflection={eff_stl_deflection!r},
                  preview_only={preview_only_stl!r},
                  track_per_solid_triangles=bool(
                      preserve_step_colors_flag
                      and (_solid_count > 1 or any(c.get("rgb") for c in _solid_colors))
                  ),
              )
              if not _stl_ok:
                cq.exporters.export(export_obj, {stl_path!r}, parallel=True)
            except Exception:
              cq.exporters.export(export_obj, {stl_path!r})
            if not _solid_tri_counts:
              _strip_degenerate_stl_faces({stl_path!r})
            _timings["stl_export_s"] = round(time.monotonic() - _tp, 3)
          if render_views_flag:
            _mark_phase("svg_export")
            _tp = time.monotonic()
            _svg_rem_s = _soft_deadline - _tp
            _svg_face_count = _count_shape_faces(cq_shape.wrapped, cq_shape)
            if _svg_rem_s < 8.0:
              _svg_skipped_reason = (
                  f"remaining_budget_s={{round(max(0.0, _svg_rem_s), 1)}}s < 8.0s"
              )
              if os.path.exists({svg_path!r}):
                try:
                  os.remove({svg_path!r})
                except OSError:
                  pass
              _gemcad_warnings.append(
                  f"Skipped HLR SVG export to stay inside tool watchdog: {{_svg_skipped_reason}}"
              )
            elif _svg_face_count > {int(_SVG_HLR_MAX_FACES)}:
              _svg_skipped_reason = (
                  f"face_count={{_svg_face_count}} exceeds HLR limit ({int(_SVG_HLR_MAX_FACES)})"
              )
              if os.path.exists({svg_path!r}):
                try:
                  os.remove({svg_path!r})
                except OSError:
                  pass
              _gemcad_warnings.append(
                  f"Skipped HLR SVG export: {{_svg_skipped_reason}}"
              )
            else:
              try:
                cq.exporters.export(export_obj, {svg_path!r}, exportType="SVG")
              except Exception:
                pass
            _timings["svg_export_s"] = round(time.monotonic() - _tp, 3)
          _mark_phase("brep_metrology")
          _tp = time.monotonic()
          bb = cq_shape.BoundingBox()
          com = (
              cq_shape.Center()
              if hasattr(cq_shape, "Center")
              else cq.Shape.centerOfMass(cq_shape)
          )
          _cq_is_valid, _validity_skipped_reason = _bounded_brep_is_valid(
              getattr(cq_shape, "wrapped", None),
              cq_shape,
              _solid_count,
              brep_valid,
              validity_attr="isValid",
              precounted_faces=_svg_face_count,
          )
          _cq_vol_mm3 = 0.0
          _cq_area_mm2 = 0.0
          if (_soft_deadline - time.monotonic()) >= 2.0:
            try:
              _cq_vol_mm3 = round(float(cq_shape.Volume()), 6)
            except Exception:
              _cq_vol_mm3 = 0.0
            if (_soft_deadline - time.monotonic()) >= 1.5:
              try:
                _cq_area_mm2 = round(float(cq_shape.Area()), 6)
              except Exception:
                _cq_area_mm2 = 0.0
          else:
            _gemcad_warnings.append(
                "Skipped volume/area metrology to stay inside tool watchdog."
            )
          _timings["brep_metrology_s"] = round(time.monotonic() - _tp, 3)
          if run_interference_audit_flag:
            _mark_phase("interference_audit")
            _tp = time.monotonic()
            _rem_audit_budget = min(_audit_budget_s, max(0.0, _soft_deadline - _tp))
            if _rem_audit_budget < 2.0:
              _audit_skip_msg = (
                  f"Skipped OCCT interference audit to stay inside tool watchdog"
                  f" (remaining_budget_s={{round(_rem_audit_budget, 1)}}s < 2.0s)."
              )
              interference_rep = {{
                  "skipped": True,
                  "run_interference_audit": True,
                  "partial_audit": True,
                  "budget_exceeded": True,
                  "spatial_audit_passed": None,
                  "reason": _audit_skip_msg,
                  "warning": _audit_skip_msg,
              }}
              _gemcad_warnings.append(_audit_skip_msg)
            else:
              interference_rep = _audit_assembly_interference(
                  cq_shape.wrapped,
                  _declared_interferences,
                  contact_tol,
                  enclosure_solid_indices=_enclosure_solid_indices,
                  audit_budget_s=_rem_audit_budget,
              )
              if isinstance(interference_rep, dict) and interference_rep.get("warning"):
                _gemcad_warnings.append(str(interference_rep["warning"]))
            _timings["interference_audit_s"] = round(time.monotonic() - _tp, 3)
          else:
            interference_rep = {{
                "skipped": True,
                "run_interference_audit": False,
                "partial_audit": False,
                "budget_exceeded": False,
                "spatial_audit_passed": None,
                "reason": "Skipped by caller (run_interference_audit=False).",
            }}
            _timings["interference_audit_s"] = 0.0
          constraint_summary = _inspect_constraints_and_solids(target, cq_shape.wrapped, ns)
          _per_solid_stls = _export_per_solid_stls_if_requested(
              cq_shape.wrapped,
              step_stem_prefix,
              export_per_solid_stls_flag,
              named_labels=constraint_summary.get("named_part_labels", ()),
              fallback_shape=cq_shape,
              engine_name="cadquery",
              cq_mod=cq,
              lin_def=0.03,
              explicit_deflection={eff_stl_deflection!r},
              preview_only=False,
          )
          _section_ok = _export_section_stl_if_requested(
              cq_shape.wrapped, {req_section_plane!r}, {req_section_offset!r}, {section_stl_path!r}
          )
          payload = {{
              "engine": "cadquery",
              "engine_version": getattr(cq, "__version__", ""),
              "volume_mm3": _cq_vol_mm3,
              "surface_area_mm2": _cq_area_mm2,
              "center_of_mass_mm": [round(float(com.x), 6), round(float(com.y), 6), round(float(com.z), 6)],
              "bounding_box_mm": {{
                  "x_min": round(float(bb.xmin), 6),
                  "y_min": round(float(bb.ymin), 6),
                  "z_min": round(float(bb.zmin), 6),
                  "x_max": round(float(bb.xmax), 6),
                  "y_max": round(float(bb.ymax), 6),
                  "z_max": round(float(bb.zmax), 6),
                  "size_xyz": [
                      round(float(bb.xlen), 6),
                      round(float(bb.ylen), 6),
                      round(float(bb.zlen), 6),
                  ],
              }},
              "topology_counts": {{
                  "solids": _solid_count,
                  "shells": len(cq_shape.Shells()),
                  "faces": len(cq_shape.Faces()),
                  "edges": len(cq_shape.Edges()),
                  "vertices": len(cq_shape.Vertices()),
              }},
              "is_valid": _cq_is_valid,
              "is_valid_brep": _cq_is_valid,
              "brep_healed_via_shapefix": bool(was_healed),
              "assembly_interference_audit": interference_rep,
              "joint_constraint_summary": constraint_summary,
              "per_solid_stls": _per_solid_stls,
              "solid_colors": _solid_colors,
              "solid_triangle_counts": _solid_tri_counts,
              "section_stl_generated": bool(_section_ok),
              **({{"validity_check_skipped": _validity_skipped_reason}} if _validity_skipped_reason else {{}}),
              **({{"svg_skipped_reason": _svg_skipped_reason}} if _svg_skipped_reason else {{}}),
          }}
        else:
          import build123d as bd
          def _unwrap_bd_target(obj):
            _cls_name = type(obj).__name__
            if _cls_name == "BuildPart" or (hasattr(obj, "part") and not hasattr(obj, "wrapped")):
              _part_val = getattr(obj, "part", None)
              if _part_val is not None:
                return _part_val
            if _cls_name == "BuildSketch" or (hasattr(obj, "sketch") and not hasattr(obj, "wrapped")):
              _sketch_val = getattr(obj, "sketch", None)
              if _sketch_val is not None:
                return _sketch_val
            if _cls_name == "BuildLine" or (hasattr(obj, "line") and not hasattr(obj, "wrapped")):
              _line_val = getattr(obj, "line", None)
              if _line_val is not None:
                return _line_val
            _wrapped_raw = _wrap_raw_topods_if_needed(obj, getattr(bd, "Shape", None))
            if _wrapped_raw is not obj:
              _gemcad_warnings.append(
                  "Auto-wrapped raw OCP TopoDS_Shape into build123d.Shape before export."
              )
              return _wrapped_raw
            return obj

          b_shape = _unwrap_bd_target(target)
          _shape_list_cls = getattr(bd, "ShapeList", None)
          _is_seq_result = (
              isinstance(b_shape, (list, tuple))
              or (_shape_list_cls is not None and isinstance(b_shape, _shape_list_cls))
              or type(b_shape).__name__ == "ShapeList"
          )
          if _is_seq_result:
            _seq_type_name = type(b_shape).__name__
            _valid_items = []
            _dropped_null = 0
            for _it in list(b_shape):
              _u_it = _unwrap_bd_target(_it)
              if _is_shape_null(_u_it):
                _dropped_null += 1
              else:
                _valid_items.append(_u_it)
            if _dropped_null:
              _gemcad_warnings.append(
                  f"Auto-Compound export filtered out {{_dropped_null}} null TopoDS_Shape item(s) from {{_seq_type_name}}."
              )
            if not _valid_items:
              _empty_seq_err = (
                  f"empty_or_null_shape: {{_seq_type_name}} contained 0 non-null shapes "
                  f"(filtered {{_dropped_null}} null item(s)) before STEP export. "
                  "Verify boolean operations, extrusions, and selectors produced valid geometry."
              )
              _write_driver_error({{
                  "error_code": "empty_or_null_shape",
                  "error": _empty_seq_err,
                  "warnings": _gemcad_warnings,
              }})
              raise ValueError(_empty_seq_err)
            try:
              b_shape = bd.Compound(children=_valid_items)
            except Exception:
              b_shape = _valid_items[0] if len(_valid_items) == 1 else bd.Compound(_valid_items)
            _gemcad_warnings.append(
                f"Auto-wrapped {{len(_valid_items)}} non-null shape(s) from {{_seq_type_name}} into Compound before STEP export."
            )

          if _is_shape_null(b_shape) or _count_shape_entities(b_shape, ("solids", "faces", "edges")) == 0:
            _empty_bd_err = (
                f"empty_or_null_shape: final {{type(b_shape).__name__}} is null or has 0 solids/faces/edges "
                "before STEP export. Check that boolean subtractions did not erase the entire body and that "
                "builders/sketches produced valid geometry."
            )
            _write_driver_error({{
                "error_code": "empty_or_null_shape",
                "error": _empty_bd_err,
                "warnings": _gemcad_warnings,
            }})
            raise ValueError(_empty_bd_err)

          def _safe_topo_count(shp_obj, attr_name):
            try:
              fn = getattr(shp_obj, attr_name, None)
              return len(fn()) if callable(fn) else 0
            except Exception:
              return 0
          _solid_count = _safe_topo_count(b_shape, "solids")
          _heal_face_count = _safe_topo_count(b_shape, "faces")
          _mark_phase("shape_heal")
          _tp = time.monotonic()
          healed_w, was_healed, brep_valid = _heal_ocp_shape_if_needed(
              getattr(b_shape, "wrapped", None),
              solid_count=_solid_count,
              face_count=_heal_face_count if _heal_face_count > 0 else None,
          )
          _timings["shape_heal_s"] = round(time.monotonic() - _tp, 3)
          if was_healed:
            try:
              _bd_cast = bd.Shape.cast(healed_w)
              b_shape = _bd_cast if _bd_cast is not None else bd.Shape(healed_w)
            except Exception:
              try:
                b_shape = bd.Compound(healed_w)
              except Exception:
                b_shape = bd.Shape(healed_w)
            _solid_count = _safe_topo_count(b_shape, "solids")
          _attached_parent = getattr(b_shape, "parent", None)
          if _attached_parent is not None:
            _parent_label = (
                getattr(_attached_parent, "label", "")
                or type(_attached_parent).__name__
            )
            try:
              b_shape.parent = None
              _gemcad_warnings.append(
                  f"Detached sub-shape from parent assembly ({{_parent_label}}) before STEP export so build123d XDE exports root geometry."
              )
            except Exception:
              try:
                _detached_shape = bd.Shape.cast(b_shape.wrapped)
              except Exception:
                _detached_shape = None
              if _detached_shape is not None:
                b_shape = _detached_shape
                _gemcad_warnings.append(
                    f"Re-wrapped sub-shape detached from parent assembly ({{_parent_label}}) before STEP export."
                )
          _mark_phase("step_export")
          _tp = time.monotonic()
          bd.export_step(b_shape, {step_path!r})
          _timings["step_export_s"] = round(time.monotonic() - _tp, 3)
          _solid_colors = _extract_solid_colors_for_render(
              target, b_shape, {step_path!r}, preserve_step_colors_flag
          )
          _solid_tri_counts = []
          _svg_skipped_reason = ""
          _svg_face_count = None
          if need_stl_flag:
            _mark_phase("stl_export")
            _tp = time.monotonic()
            _fb_tol = {(eff_stl_deflection if eff_stl_deflection is not None else 0.02)!r}
            try:
              _stl_ok, _solid_tri_counts = _export_parallel_occt_stl(
                  b_shape.wrapped,
                  {stl_path!r},
                  lin_def=0.02,
                  ang_def=0.2,
                  explicit_deflection={eff_stl_deflection!r},
                  preview_only={preview_only_stl!r},
                  track_per_solid_triangles=bool(
                      preserve_step_colors_flag
                      and (_solid_count > 1 or any(c.get("rgb") for c in _solid_colors))
                  ),
              )
              if not _stl_ok:
                sig = inspect.signature(bd.export_stl)
                if "tolerance" in sig.parameters and "angular_tolerance" in sig.parameters:
                  bd.export_stl(b_shape, {stl_path!r}, tolerance=_fb_tol, angular_tolerance=0.2)
                else:
                  bd.export_stl(b_shape, {stl_path!r})
            except Exception:
              bd.export_stl(b_shape, {stl_path!r})
            if not _solid_tri_counts:
              _strip_degenerate_stl_faces({stl_path!r})
            _timings["stl_export_s"] = round(time.monotonic() - _tp, 3)
          if render_views_flag:
            _mark_phase("svg_export")
            _tp = time.monotonic()
            _svg_rem_s = _soft_deadline - _tp
            _svg_face_count = _count_shape_faces(b_shape.wrapped, b_shape)
            if _svg_rem_s < 8.0:
              _svg_skipped_reason = (
                  f"remaining_budget_s={{round(max(0.0, _svg_rem_s), 1)}}s < 8.0s"
              )
              if os.path.exists({svg_path!r}):
                try:
                  os.remove({svg_path!r})
                except OSError:
                  pass
              _gemcad_warnings.append(
                  f"Skipped HLR SVG export to stay inside tool watchdog: {{_svg_skipped_reason}}"
              )
            elif _svg_face_count > {int(_SVG_HLR_MAX_FACES)}:
              _svg_skipped_reason = (
                  f"face_count={{_svg_face_count}} exceeds HLR limit ({int(_SVG_HLR_MAX_FACES)})"
              )
              if os.path.exists({svg_path!r}):
                try:
                  os.remove({svg_path!r})
                except OSError:
                  pass
              _gemcad_warnings.append(
                  f"Skipped HLR SVG export: {{_svg_skipped_reason}}"
              )
            else:
              try:
                exporter = bd.ExportSVG(scale=1.0)
                exporter.add_shape(b_shape)
                exporter.write({svg_path!r})
              except Exception:
                pass
            _timings["svg_export_s"] = round(time.monotonic() - _tp, 3)
          _mark_phase("brep_metrology")
          _tp = time.monotonic()
          bb = b_shape.bounding_box()
          _bb_ymin = float(bb.ymin if hasattr(bb, "ymin") else bb.min.Y)
          _com_xyz = None
          if (_soft_deadline - time.monotonic()) >= 2.0 and hasattr(b_shape, "center"):
            try:
              _com_v = b_shape.center()
              _com_xyz = [round(float(_com_v.X), 6), round(float(_com_v.Y), 6), round(float(_com_v.Z), 6)]
            except Exception:
              _com_xyz = None
          if _com_xyz is None and (_soft_deadline - time.monotonic()) >= 2.0 and hasattr(b_shape, "wrapped"):
            try:
              from OCP.BRepGProp import BRepGProp
              from OCP.GProp import GProp_GProps
              _gp_com = GProp_GProps()
              BRepGProp.VolumeProperties_s(b_shape.wrapped, _gp_com)
              if abs(float(_gp_com.Mass())) > 1e-9:
                _pt_com = _gp_com.CentreOfMass()
                _com_xyz = [round(float(_pt_com.X()), 6), round(float(_pt_com.Y()), 6), round(float(_pt_com.Z()), 6)]
            except Exception:
              _com_xyz = None
          if _com_xyz is None and hasattr(bb, "center"):
            try:
              _bbc = bb.center()
              _com_xyz = [round(float(_bbc.X), 6), round(float(_bbc.Y), 6), round(float(_bbc.Z), 6)]
            except Exception:
              _com_xyz = None
          if _com_xyz is None:
            _com_xyz = [
                round(0.5 * (float(bb.min.X) + float(bb.max.X)), 6),
                round(0.5 * (_bb_ymin + float(bb.max.Y)), 6),
                round(0.5 * (float(bb.min.Z) + float(bb.max.Z)), 6),
            ]
          _vol_mm3 = 0.0
          _area_mm2 = 0.0
          if (_soft_deadline - time.monotonic()) >= 2.0:
            try:
              _vol_mm3 = round(float(b_shape.volume), 6)
            except Exception:
              _vol_mm3 = 0.0
              if hasattr(b_shape, "wrapped"):
                try:
                  from OCP.BRepGProp import BRepGProp
                  from OCP.GProp import GProp_GProps
                  _gp_vol = GProp_GProps()
                  BRepGProp.VolumeProperties_s(b_shape.wrapped, _gp_vol)
                  _vol_mm3 = round(abs(float(_gp_vol.Mass())), 6)
                except Exception:
                  _vol_mm3 = 0.0
            if (_soft_deadline - time.monotonic()) >= 1.5:
              try:
                _area_mm2 = round(float(b_shape.area), 6)
              except Exception:
                _area_mm2 = 0.0
                if hasattr(b_shape, "wrapped"):
                  try:
                    from OCP.BRepGProp import BRepGProp
                    from OCP.GProp import GProp_GProps
                    _gp_area = GProp_GProps()
                    BRepGProp.SurfaceProperties_s(b_shape.wrapped, _gp_area)
                    _area_mm2 = round(abs(float(_gp_area.Mass())), 6)
                  except Exception:
                    _area_mm2 = 0.0
          else:
            _gemcad_warnings.append(
                "Skipped volume/area metrology to stay inside tool watchdog."
            )
          _b_valid, _validity_skipped_reason = _bounded_brep_is_valid(
              getattr(b_shape, "wrapped", None),
              b_shape,
              _solid_count,
              brep_valid,
              validity_attr="is_valid",
              precounted_faces=_svg_face_count,
          )
          _timings["brep_metrology_s"] = round(time.monotonic() - _tp, 3)
          if run_interference_audit_flag:
            _mark_phase("interference_audit")
            _tp = time.monotonic()
            _rem_audit_budget = min(_audit_budget_s, max(0.0, _soft_deadline - _tp))
            if _rem_audit_budget < 2.0:
              _audit_skip_msg = (
                  f"Skipped OCCT interference audit to stay inside tool watchdog"
                  f" (remaining_budget_s={{round(_rem_audit_budget, 1)}}s < 2.0s)."
              )
              interference_rep = {{
                  "skipped": True,
                  "run_interference_audit": True,
                  "partial_audit": True,
                  "budget_exceeded": True,
                  "spatial_audit_passed": None,
                  "reason": _audit_skip_msg,
                  "warning": _audit_skip_msg,
              }}
              _gemcad_warnings.append(_audit_skip_msg)
            else:
              interference_rep = _audit_assembly_interference(
                  b_shape.wrapped,
                  _declared_interferences,
                  contact_tol,
                  enclosure_solid_indices=_enclosure_solid_indices,
                  audit_budget_s=_rem_audit_budget,
              )
              if isinstance(interference_rep, dict) and interference_rep.get("warning"):
                _gemcad_warnings.append(str(interference_rep["warning"]))
            _timings["interference_audit_s"] = round(time.monotonic() - _tp, 3)
          else:
            interference_rep = {{
                "skipped": True,
                "run_interference_audit": False,
                "partial_audit": False,
                "budget_exceeded": False,
                "spatial_audit_passed": None,
                "reason": "Skipped by caller (run_interference_audit=False).",
            }}
            _timings["interference_audit_s"] = 0.0
          constraint_summary = _inspect_constraints_and_solids(target, b_shape.wrapped, ns)
          _per_solid_stls = _export_per_solid_stls_if_requested(
              b_shape.wrapped,
              step_stem_prefix,
              export_per_solid_stls_flag,
              named_labels=constraint_summary.get("named_part_labels", ()),
              fallback_shape=b_shape,
              engine_name="build123d",
              bd_mod=bd,
              lin_def=0.02,
              explicit_deflection={eff_stl_deflection!r},
              preview_only=False,
          )
          _section_ok = _export_section_stl_if_requested(
              b_shape.wrapped, {req_section_plane!r}, {req_section_offset!r}, {section_stl_path!r}
          )
          payload = {{
              "engine": "build123d",
              "engine_version": getattr(bd, "__version__", ""),
              "volume_mm3": _vol_mm3,
              "surface_area_mm2": _area_mm2,
              "center_of_mass_mm": _com_xyz,
              "bounding_box_mm": {{
                  "x_min": round(float(bb.min.X), 6),
                  "y_min": round(_bb_ymin, 6),
                  "z_min": round(float(bb.min.Z), 6),
                  "x_max": round(float(bb.max.X), 6),
                  "y_max": round(float(bb.max.Y), 6),
                  "z_max": round(float(bb.max.Z), 6),
                  "size_xyz": [
                      round(float(bb.size.X), 6),
                      round(float(bb.size.Y), 6),
                      round(float(bb.size.Z), 6),
                  ],
              }},
              "topology_counts": {{
                  "solids": _solid_count,
                  "shells": _safe_topo_count(b_shape, "shells"),
                  "faces": _safe_topo_count(b_shape, "faces"),
                  "edges": _safe_topo_count(b_shape, "edges"),
                  "vertices": _safe_topo_count(b_shape, "vertices"),
              }},
              "is_valid": _b_valid,
              "is_valid_brep": _b_valid,
              "brep_healed_via_shapefix": bool(was_healed),
              "assembly_interference_audit": interference_rep,
              "joint_constraint_summary": constraint_summary,
              "per_solid_stls": _per_solid_stls,
              "solid_colors": _solid_colors,
              "solid_triangle_counts": _solid_tri_counts,
              "section_stl_generated": bool(_section_ok),
              **({{"validity_check_skipped": _validity_skipped_reason}} if _validity_skipped_reason else {{}}),
              **({{"svg_skipped_reason": _svg_skipped_reason}} if _svg_skipped_reason else {{}}),
          }}

        payload["driver_timings_s"] = _timings
        payload["warnings"] = _gemcad_warnings
        payload["user_stdout_tail"] = _stdout_tap.captured_tail()
        payload["user_stdout_chars"] = _stdout_tap.captured_chars
        _mark_phase("done")
        with open({meta_json_path!r}, "w", encoding="utf-8") as mf:
          json.dump(payload, mf)
        """)
    pathlib.Path(driver_path).write_text(driver_src, encoding="utf-8")
    for p_clean in (meta_json_path, phase_json_path, error_json_path):
      if os.path.exists(p_clean):
        os.remove(p_clean)
    run_start_ts = time.time()
    if progress_meta is not None:
      progress_meta["run_start_ts"] = run_start_ts

    if float(eff_timeout_s) <= float(DEFAULT_CADQUERY_SYNC_WAIT_S):
      timeout_remediation = (
          f"Split large multi-part {chosen_engine} assemblies into separate"
          " B-Rep part builds combined cleanly at export, omit `timeout_s` so"
          f" the default {int(DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S)}s watchdog"
          f" uses {int(DEFAULT_CADQUERY_SYNC_WAIT_S)}s auto-async `job_id`"
          " handoff, or pass `timeout_s >= 90` if a complex B-Rep export"
          f" legitimately requires {rem_label}."
      )
    elif float(eff_timeout_s) < float(DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S):
      timeout_remediation = (
          f"Split large multi-part {chosen_engine} assemblies into separate"
          " B-Rep part builds combined cleanly at export, or omit `timeout_s`"
          " / pass a higher explicit `timeout_s` (default watchdog is"
          f" {int(DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S)}s) if a complex"
          f" B-Rep export legitimately requires {rem_label}."
      )
    else:
      timeout_remediation = (
          f"Split large multi-part {chosen_engine} assemblies into separate"
          " B-Rep part builds combined cleanly at export, or pass a higher"
          " explicit `timeout_s` (currently"
          f" {int(round(float(eff_timeout_s)))}s; default watchdog is"
          f" {int(DEFAULT_CADQUERY_BUILD123D_WATCHDOG_S)}s) if a complex"
          f" B-Rep export legitimately requires {rem_label}."
      )
    proc, timeout_err, warm_meta = self._run_ocp_driver_checked(
        py_bin=py_bin,
        engine=chosen_engine,
        driver_path=driver_path,
        cwd=eff_working_dir,
        env=exec_env,
        timeout_s=eff_timeout_s,
        remediation=timeout_remediation,
    )
    if timeout_err is not None:
      timeout_err["engine"] = chosen_engine
      if os.path.isfile(phase_json_path):
        try:
          phase_info = json.loads(
              pathlib.Path(phase_json_path).read_text(encoding="utf-8")
          )
          timed_out_phase = phase_info.get("phase", "")
          timeout_err["timed_out_phase"] = timed_out_phase
          timeout_err["driver_timings_s"] = phase_info.get("timings_s", {})
          if timed_out_phase and timeout_err.get("timed_out"):
            reported_to_s = max(
                float(eff_timeout_s or 0.0),
                float(timeout_err.get("timeout_s") or 0.0),
            )
            timeout_err["error"] = (
                f"cadquery_or_build123d_execute ({chosen_engine}) timed out"
                f" after {round(reported_to_s, 1)}s"
                f" during phase {timed_out_phase!r}."
            )
          if timed_out_phase in ("user_code", "user_script"):
            with self._state_lock:
              streak = (
                  self._consecutive_user_code_timeouts.get(chosen_engine, 0) + 1
              )
              self._consecutive_user_code_timeouts[chosen_engine] = streak
            timeout_err["consecutive_timeout_streak"] = streak
            code_low = str(python_code or "").lower()
            has_shell_offset = any(
                tok in code_low
                for tok in ("offset(", "thicken(", "shell(", "brepoffset")
            )
            has_step_or_heavy_ocp = any(
                tok in code_low
                for tok in (
                    "stepcontrol_reader",
                    "stepcafcontrol_reader",
                    "import_step",
                    "brepextrema",
                    "brepalgoapi",
                    "topexp_explorer",
                )
            )
            has_boolean_or_fillet_or_pattern = any(
                tok in code_low
                for tok in (
                    "fillet(",
                    "chamfer(",
                    "polarlocations",
                    "gridlocations",
                    "hexlocations",
                    "loft(",
                    "sweep(",
                    ".fuse(",
                    ".cut(",
                    "mode.subtract",
                )
            )
            if has_step_or_heavy_ocp and not has_shell_offset:
              occt_hint = (
                  " Timed out during user script execution on STEP/OCCT"
                  " assembly inspection or boolean/distance queries: prefer"
                  " `gemcad_query_model_db(file_path=...,"
                  " detail_level='summary'` or `component_filter=...)` for fast"
                  " SQL queries on large STEPs, use the pre-loaded"
                  " binary-cached `gemcad_load_step_cached(step_path)` and"
                  " broad-phase `gemcad_exact_clearance(step_path,"
                  " aabb_margin_mm=5.0)` helpers instead of cold"
                  " `STEPCAFControl_Reader` + brute-force `BRepExtrema` loops,"
                  " and pass `skip_export=True` when reading/measuring."
              )
            elif has_shell_offset:
              occt_hint = (
                  " Timed out during user script execution: check for OCCT"
                  " `offset()`, `thicken()`, or `shell()` self-intersections"
                  " on curved/lofted/swept surfaces and replace with an"
                  " explicit outer-minus-inner boolean subtraction or lofted"
                  " inner/outer shells."
              )
            elif has_boolean_or_fillet_or_pattern:
              occt_hint = (
                  " Timed out during user script execution on OCCT booleans,"
                  " fillets, sweeps, or repeated patterns: avoid fusing large"
                  " arrays or complex fillets in one monolithic step; combine"
                  " independent sub-solids as a `Compound` instead of boolean"
                  " union where touching faces are unnecessary, and defer"
                  " cosmetic fillets until base geometry builds fast."
              )
            else:
              occt_hint = (
                  " Timed out during user script execution: check for OCCT"
                  " `offset()`, `thicken()`, `shell()`, or heavy boolean loops"
                  " stalling single-threaded OpenCASCADE."
              )
            streak_prefix = ""
            if streak >= 2:
              timeout_err["streak_breaker"] = True
              streak_prefix = (
                  f"Consecutive user_code timeout #{streak} for"
                  f" {chosen_engine}: STOP re-running the same monolithic"
                  " script. Profile per-section build time with"
                  " `time.perf_counter()`, bisect into smaller sub-parts, and"
                  " verify base geometry builds in <15s before re-enabling"
                  " expensive booleans, patterns, or fillets. "
              )
            timeout_err["remediation"] = (
                f"{streak_prefix}{timeout_err.get('remediation', '')}"
                f"{occt_hint}"
            ).strip()
          elif timed_out_phase == "interference_audit":
            audit_hint = (
                " Timed out during OCCT assembly interference auditing: retry"
                " with `run_interference_audit=False` to preserve the exported"
                " STEP/metrology/renders on dense multi-solid assemblies."
            )
            timeout_err["remediation"] = (
                f"{timeout_err.get('remediation', '')}{audit_hint}".strip()
            )
        except ValueError:
          pass
      if not eff_skip_export and step_path and os.path.isfile(step_path):
        try:
          st_step = os.stat(step_path)
          if st_step.st_size > 0 and st_step.st_mtime >= (run_start_ts - 1.0):
            timeout_err["partial_step_path"] = step_path
            timeout_err["partial_step_bytes"] = int(st_step.st_size)
            partial_hint = (
                f" Note: STEP geometry ({int(st_step.st_size)} bytes) was"
                f" already exported to {step_path!r} before the watchdog"
                " expired during post-export processing; inspect it directly"
                " via `gemcad_viewer_open` or `gemcad_query_model_db`, or"
                " rerun with `render_views=False,"
                " run_interference_audit=False`."
            )
            timeout_err["remediation"] = (
                f"{timeout_err.get('remediation', '')}{partial_hint}".strip()
            )
        except OSError:
          pass
      return timeout_err
    assert proc is not None
    if proc.returncode != 0 or not os.path.isfile(meta_json_path):
      driver_err_info: dict[str, Any] = {}
      if os.path.isfile(error_json_path):
        try:
          loaded_err = json.loads(
              pathlib.Path(error_json_path).read_text(encoding="utf-8")
          )
          if isinstance(loaded_err, dict):
            driver_err_info = loaded_err
        except ValueError:
          driver_err_info = {}
      clean_stdout = _strip_vtk_noise_lines(proc.stdout or "")
      is_native_crash = _is_native_crash_returncode(proc.returncode)
      raw_stderr = proc.stderr or ""
      if is_native_crash:
        crash_msg = _format_native_cad_kernel_crash_message(
            chosen_engine, proc.returncode
        )
        if not raw_stderr.strip():
          raw_stderr = crash_msg
          err_msg = format_subprocess_error_message(crash_msg, "", clean_stdout)
        elif raw_stderr.strip() == crash_msg:
          err_msg = format_subprocess_error_message(crash_msg, "", clean_stdout)
        else:
          err_msg = format_subprocess_error_message(
              crash_msg, raw_stderr, clean_stdout
          )
      else:
        err_msg = format_subprocess_error_message(
            f"{chosen_engine} execution failed.", raw_stderr, clean_stdout
        )
      hints: list[str] = []
      selector_diags = driver_err_info.get("selector_diagnostics")
      geom_diags = driver_err_info.get("geometry_diagnostics") or selector_diags
      err_code = str(driver_err_info.get("error_code") or "").strip()
      if is_native_crash and not err_code:
        err_code = "cad_kernel_crash"
      import_dep = ""
      import_remediation = ""
      if not is_native_crash and _occt_env is not None:
        import_dep, import_err_code, import_remediation = (
            _occt_env.classify_import_error_dependency(
                raw_stderr if raw_stderr.strip() else clean_stdout
            )
        )
        if import_dep and (
            not err_code
            or err_code in ("fillet_or_chamfer_failed", "geometry_kernel_error")
        ):
          err_code = import_err_code
        if import_remediation:
          hints.append(import_remediation)
      if isinstance(geom_diags, list) and geom_diags:
        diag_summaries = [
            str(d.get("summary") or "")
            for d in geom_diags
            if isinstance(d, Mapping) and d.get("summary")
        ]
        if diag_summaries:
          if err_code in (
              "fillet_or_chamfer_failed",
              "geometry_kernel_error",
              "assertion_failed",
          ):
            diag_label = "Geometry diagnostics"
          else:
            diag_label = "Selector diagnostics"
          hints.append(
              f"{diag_label} (current shapes in namespace): "
              + "; ".join(diag_summaries)
          )
      if err_code == "fillet_or_chamfer_failed":
        hints.append(
            "Fillet/chamfer tip: keep radius below half the shortest adjacent"
            " edge length, fillet edge groups sequentially instead of all"
            " edges at once, or call"
            f" `cad_api_lookup(suite='{chosen_engine}', query='fillet')` for"
            " verified patterns."
        )
      elif err_code == "assertion_failed":
        hints.append(
            "Assertion failed inside CAD script: inspect `geometry_diagnostics`"
            " for actual bounding box/edge/face counts or call"
            f" `cad_api_lookup(suite='{chosen_engine}', query='selector')`"
            " when a selector or validity check failed."
        )
      if hints:
        err_msg = f"{err_msg} {' '.join(hints)}"
      err_payload: dict[str, Any] = {
          "status": "error",
          "tool": "cadquery_or_build123d_execute",
          "engine": chosen_engine,
          "exit_code": proc.returncode,
          "stdout": clean_stdout[-2000:],
          "stderr": raw_stderr[-2000:],
          "error": err_msg,
      }
      if err_code:
        err_payload["error_code"] = err_code
      if import_dep:
        err_payload["missing_dependency"] = import_dep
      if import_remediation:
        err_payload["remediation"] = import_remediation
      if isinstance(selector_diags, list) and selector_diags:
        err_payload["selector_diagnostics"] = selector_diags
      if isinstance(geom_diags, list) and geom_diags:
        err_payload["geometry_diagnostics"] = geom_diags
      rt_introspection = driver_err_info.get("runtime_introspection")
      if isinstance(rt_introspection, dict) and rt_introspection:
        err_payload["runtime_introspection"] = rt_introspection
      err_warnings = driver_err_info.get("warnings")
      if isinstance(err_warnings, list) and err_warnings:
        err_payload["warnings"] = list(err_warnings)
      if hints:
        err_payload["hints"] = hints
      if persisted_script_path:
        err_payload["persisted_script_path"] = persisted_script_path
      if warm_meta.get("used"):
        err_payload["warm_worker_reused"] = bool(warm_meta.get("reused"))
      return err_payload

    brep_meta = json.loads(
        pathlib.Path(meta_json_path).read_text(encoding="utf-8")
    )
    user_stdout_tail = brep_meta.pop("user_stdout_tail", "")
    try:
      user_stdout_chars = int(brep_meta.pop("user_stdout_chars", 0) or 0)
    except (TypeError, ValueError):
      user_stdout_chars = 0
    if brep_meta.get("inspection_only"):
      with self._state_lock:
        self.jobs_completed += 1
        self._consecutive_user_code_timeouts[chosen_engine] = 0
      insp_export_dir = os.path.abspath(self.scratch_dir)
      insp_artifacts = _collect_export_artifacts(
          [(persisted_script_path, "script")] if persisted_script_path else (),
          scan_dir=insp_export_dir,
          since_ts=run_start_ts,
      )
      inspection_payload: dict[str, Any] = {
          "status": "ok",
          "kernel": f"{chosen_engine}_ocp",
          "engine": chosen_engine,
          "inspection_only": True,
          "export_skipped": True,
          "png_paths": [],
          "step_path": "",
          "stl_path": "",
          "svg_path": "",
          "export_dir": insp_export_dir,
          "export_artifacts": insp_artifacts,
          "stdout": _strip_vtk_noise_lines(proc.stdout or "")[-4000:],
          "stderr": (proc.stderr or "")[-1000:],
          "driver_timings_s": brep_meta.get("driver_timings_s", {}),
          "persisted_script_path": (
              os.path.abspath(persisted_script_path)
              if persisted_script_path
              else ""
          ),
      }
      driver_warnings = list(brep_meta.get("warnings") or [])
      if driver_warnings:
        inspection_payload["warnings"] = driver_warnings
      if warm_meta.get("used"):
        inspection_payload["warm_worker_reused"] = bool(warm_meta.get("reused"))
      return inspection_payload

    step_path = os.path.abspath(step_path)
    step_check = verify_step_file_header(step_path)
    if need_stl and os.path.isfile(stl_path):
      eff_stl_out = os.path.abspath(stl_path)
      tris, stl_meta = parse_stl_triangles_and_metrology(eff_stl_out)
    else:
      tris = []
      raw_valid_brep = brep_meta.get("is_valid_brep", True)
      stl_meta = {
          "triangle_count": 0,
          "stl_export_skipped": not need_stl,
          "is_watertight": (
              bool(raw_valid_brep) if raw_valid_brep is not None else None
          ),
      }
      eff_stl_out = ""

    solid_colors_meta: list[dict[str, Any]] = []
    colors_per_tri: list[tuple[int, int, int]] | None = None
    if preserve_step_colors:
      raw_sc = brep_meta.get("solid_colors")
      if isinstance(raw_sc, list):
        solid_colors_meta = [dict(c) for c in raw_sc if isinstance(c, Mapping)]
      has_embedded = any(
          isinstance(c.get("rgb"), (list, tuple)) and len(c["rgb"]) >= 3
          for c in solid_colors_meta
      )
      if not has_embedded and os.path.isfile(step_path):
        ascii_cols = extract_step_solid_colors(step_path, ocp_python="")
        if any(
            isinstance(c.get("rgb"), (list, tuple)) and len(c["rgb"]) >= 3
            for c in ascii_cols
        ):
          solid_colors_meta = ascii_cols
          has_embedded = True

      raw_tri_counts = brep_meta.get("solid_triangle_counts")
      tri_counts = (
          [int(n) for n in raw_tri_counts]
          if isinstance(raw_tri_counts, list)
          else []
      )
      if tris and tri_counts and sum(tri_counts) == len(tris):
        num_s = len(tri_counts)
        built_cols: list[tuple[int, int, int]] = []
        resolved_sc: list[dict[str, Any]] = []
        for s_idx, cnt in enumerate(tri_counts):
          entry: dict[str, Any]
          if s_idx < len(solid_colors_meta):
            entry = dict(solid_colors_meta[s_idx])
          else:
            entry = {
                "index": s_idx,
                "label": f"Solid_{s_idx + 1}",
                "rgb": None,
                "source": "none",
            }
          norm_rgb = _normalize_rgb_triplet(entry.get("rgb"))
          if norm_rgb is not None:
            col_use = norm_rgb
            entry["rgb"] = list(col_use)
            entry.setdefault("source", "xcaf")
          elif num_s > 1:
            col_use = _DISTINCT_PART_PALETTE_RGB[
                s_idx % len(_DISTINCT_PART_PALETTE_RGB)
            ]
            entry["rgb"] = list(col_use)
            entry["source"] = "palette_fallback"
          else:
            col_use = (78, 134, 198)
            entry["rgb"] = list(col_use)
            entry["source"] = "default"
          resolved_sc.append(entry)
          built_cols.extend([col_use] * cnt)
        solid_colors_meta = resolved_sc
        if len(built_cols) == len(tris) and (has_embedded or num_s > 1):
          colors_per_tri = built_cols
      elif tris and has_embedded:
        # Proportional fallback when per-solid STL triangle ranges are missing.
        num_s = len(solid_colors_meta)
        built_cols = []
        for t_idx in range(len(tris)):
          s_idx = min(num_s - 1, (t_idx * num_s) // max(1, len(tris)))
          norm_rgb = _normalize_rgb_triplet(solid_colors_meta[s_idx].get("rgb"))
          if norm_rgb is not None:
            col_use = norm_rgb
          else:
            col_use = _DISTINCT_PART_PALETTE_RGB[
                s_idx % len(_DISTINCT_PART_PALETTE_RGB)
            ]
          built_cols.append(col_use)
        colors_per_tri = built_cols

    png_out = os.path.abspath(os.path.splitext(step_path)[0] + "_views.png")
    if eff_render_views and tris:
      multiview_png = render_multiview_triangles_png(
          tris, png_out, colors_per_tri=colors_per_tri
      )
    else:
      multiview_png = ""
    section_cut_png = ""
    if section_stl_path and os.path.isfile(section_stl_path):
      sec_tris, _ = parse_stl_triangles_and_metrology(section_stl_path)
      if sec_tris:
        sec_png_out = os.path.abspath(
            os.path.splitext(step_path)[0] + "_section_views.png"
        )
        section_cut_png = render_multiview_triangles_png(sec_tris, sec_png_out)

    self.active_step_path = step_path
    if eff_stl_out:
      self.active_stl_path = eff_stl_out
    with self._state_lock:
      self.jobs_completed += 1
      self._consecutive_user_code_timeouts[chosen_engine] = 0

    brep_meta["area_mm2"] = brep_meta.get("surface_area_mm2", 0)
    brep_meta["faces"] = brep_meta.get("topology_counts", {}).get("faces", 0)
    brep_meta["is_watertight"] = stl_meta.get("is_watertight", False)
    if solid_colors_meta:
      brep_meta["solid_colors"] = solid_colors_meta

    interference_audit = brep_meta.get("assembly_interference_audit")
    if isinstance(interference_audit, dict) and interference_audit.get(
        "skipped"
    ):
      spatial_passed: bool | None = None
    else:
      spatial_passed = (
          bool(interference_audit.get("spatial_audit_passed", False))
          if isinstance(interference_audit, dict)
          else False
      )

    png_paths: list[str] = []
    for cand_png in (multiview_png, section_cut_png):
      if cand_png and cand_png not in png_paths:
        png_paths.append(cand_png)

    svg_skipped_reason = str(brep_meta.get("svg_skipped_reason") or "")
    eff_svg_out = (
        os.path.abspath(svg_path)
        if (not svg_skipped_reason and os.path.isfile(svg_path))
        else ""
    )
    eff_script_out = (
        os.path.abspath(persisted_script_path) if persisted_script_path else ""
    )
    joint_summary = (
        brep_meta.pop("joint_constraint_summary", {})
        if isinstance(brep_meta, dict)
        else {}
    )
    per_solid_stls_list = brep_meta.get("per_solid_stls", [])
    explicit_artifact_pairs: list[tuple[str, str]] = [
        (step_path, "step"),
        (eff_stl_out, "stl"),
        (eff_svg_out, "svg"),
        (multiview_png, "multiview_png"),
        (section_cut_png, "section_cut_png"),
        (eff_script_out, "script"),
    ]
    if isinstance(per_solid_stls_list, list):
      for ps_item in per_solid_stls_list:
        if isinstance(ps_item, Mapping) and ps_item.get("stl_path"):
          explicit_artifact_pairs.append(
              (str(ps_item["stl_path"]), "per_solid_stl")
          )
    export_dir_abs = os.path.abspath(os.path.dirname(step_path))
    export_artifacts = _collect_export_artifacts(
        explicit_artifact_pairs,
        scan_dir=export_dir_abs,
        since_ts=run_start_ts,
    )
    if os.path.abspath(self.scratch_dir) != export_dir_abs:
      extra_scratch_arts = _collect_export_artifacts(
          (),
          scan_dir=os.path.abspath(self.scratch_dir),
          since_ts=run_start_ts,
      )
      seen_art_paths = {a["path"] for a in export_artifacts}
      for art in extra_scratch_arts:
        if art["path"] not in seen_art_paths:
          export_artifacts.append(art)
          seen_art_paths.add(art["path"])

    out_payload: dict[str, Any] = {
        "status": "ok",
        "kernel": f"{chosen_engine}_ocp",
        "engine": chosen_engine,
        "png_paths": png_paths,
        "step_path": step_path,
        "stl_path": eff_stl_out,
        "svg_path": eff_svg_out,
        "export_dir": export_dir_abs,
        "export_artifacts": export_artifacts,
        "preserve_step_colors": bool(preserve_step_colors),
        "solid_colors": solid_colors_meta,
        "step_verification": step_check,
        "brep_metrology": brep_meta,
        "spatial_audit_passed": spatial_passed,
        "joint_constraint_summary": joint_summary,
        "mesh_verification": stl_meta,
        "viewport_png": multiview_png,
        "multiview_6angle_png": multiview_png,
        "section_cut_png": section_cut_png,
        "per_solid_stls": per_solid_stls_list,
        "persisted_script_path": eff_script_out,
    }
    if warm_meta.get("used"):
      out_payload["warm_worker_reused"] = bool(warm_meta.get("reused"))
    # Surface only Python-level user `print` output captured by the driver's
    # stdout tap (excludes fd-level OCCT C++ messenger banners).
    raw_user_stdout = str(user_stdout_tail or "")
    clean_success_stdout = raw_user_stdout.strip()
    if clean_success_stdout:
      shown_stdout = clean_success_stdout[-4000:]
      omitted_chars = max(0, user_stdout_chars - len(shown_stdout))
      if omitted_chars and (
          len(clean_success_stdout) > 4000
          or user_stdout_chars > len(raw_user_stdout)
      ):
        out_payload["stdout"] = (
            f"...[truncated {omitted_chars} chars]...\n" + shown_stdout
        )
      else:
        out_payload["stdout"] = shown_stdout
    if svg_skipped_reason:
      out_payload["svg_skipped_reason"] = svg_skipped_reason
    driver_warnings = list(brep_meta.get("warnings") or [])
    if export_path_warning:
      driver_warnings.append(export_path_warning)
    if driver_warnings:
      out_payload["warnings"] = driver_warnings
    if parsed_expected_parts:
      named_labels = joint_summary.get("named_part_labels", ())
      part_completion = _evaluate_part_completion(
          parsed_expected_parts,
          named_labels=named_labels,
          step_path=step_path,
          stl_path=eff_stl_out,
          work_dir=self.scratch_dir,
      )
      brep_meta["part_completion"] = part_completion
      out_payload["part_completion"] = part_completion
    if reference_stl_path and os.path.isfile(reference_stl_path):
      out_payload["mesh_comparison"] = self.compare_brep_to_mesh(
          step_path=step_path,
          stl_path=reference_stl_path,
          timeout_s=eff_timeout_s,
      )
    if inspect_context_path and os.path.isfile(inspect_context_path):
      ctx_res = self.inspect_drawing_or_mesh_context(
          file_path=inspect_context_path,
          timeout_s=eff_timeout_s,
      )
      out_payload["context_inspection"] = ctx_res
      if isinstance(ctx_res, Mapping):
        for k_png in (
            "full_page_png",
            "left_half_png",
            "right_half_png",
            "viewport_png",
        ):
          val_p = ctx_res.get(k_png)
          if isinstance(val_p, str) and val_p and val_p not in png_paths:
            png_paths.append(val_p)
        q_pngs = ctx_res.get("quadrant_pngs")
        if isinstance(q_pngs, Mapping):
          for qv in q_pngs.values():
            if isinstance(qv, str) and qv and qv not in png_paths:
              png_paths.append(qv)
        elif isinstance(q_pngs, list):
          for qv in q_pngs:
            if isinstance(qv, str) and qv and qv not in png_paths:
              png_paths.append(qv)
    if run_physics_check:
      out_payload["physics_check"] = self.mujoco_assembly_physics_check(
          step_path=step_path,
          fixed_solid_indices=physics_fixed_solid_indices,
          gravity=physics_gravity,
          duration_s=physics_duration_s,
          timeout_s=eff_timeout_s,
      )
    return out_payload

  def mujoco_assembly_physics_check(
      self,
      step_path: str = "",
      fixed_solid_indices: str = "0",
      gravity: str = "0,0,-9.81",
      duration_s: float = 0.4,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs a real MuJoCo rigid-body gravity/retention simulation on a multi-solid `.STEP` assembly.

    Extracts each B-Rep solid, preserves concave grooves/pockets/shoulders via
    `coacd` convex decomposition, fixes the specified base/housing solid(s),
    places `<freejoint/>` on remaining solids, and steps MuJoCo under gravity
    to verify moving or rolling parts stay physically retained.
    """
    cand_path = step_path or self.active_step_path or self.active_stl_path
    if not cand_path or not os.path.isfile(cand_path):
      return {
          "status": "error",
          "error": f"Assembly path not found: {cand_path!r}",
      }
    cand_path = os.path.abspath(cand_path)
    mj_py = self._find_python_with_module("mujoco")
    if not mj_py:
      return self._unavailable_response(
          "mujoco_assembly_physics_check",
          "mujoco",
          "Python package `mujoco` is not installed in the CAD venv.",
      )

    try:
      grav_xyz = [float(x.strip()) for x in str(gravity).split(",")]
      if len(grav_xyz) != 3:
        raise ValueError("gravity must have 3 comma-separated floats")
    except Exception:
      grav_xyz = [0.0, 0.0, -9.81]

    call_uid = uuid.uuid4().hex[:10]
    out_json = os.path.join(
        self.scratch_dir, f"_mujoco_physics_check_{call_uid}.json"
    )
    driver_code = f"""import os, sys
_drv_dir = os.path.dirname(os.path.abspath(__file__))
sys.path[:] = [p for p in sys.path if p not in ("", ".", _drv_dir)]
import json, tempfile, time
import numpy as np
import trimesh
import mujoco
try:
  import coacd
  _HAS_COACD = True
except Exception:
  _HAS_COACD = False

t0 = time.time()
cand_path = {cand_path!r}
fixed_spec = {str(fixed_solid_indices)!r}.strip().lower()
grav = {grav_xyz!r}
duration_s = float({float(duration_s)!r})
tmp = tempfile.mkdtemp(prefix="gemcad_mj_")

meshes = []
if cand_path.lower().endswith((".step", ".stp")):
  from OCP.BRepMesh import BRepMesh_IncrementalMesh
  from OCP.STEPControl import STEPControl_Reader
  from OCP.StlAPI import StlAPI_Writer
  from OCP.TopExp import TopExp_Explorer
  from OCP.TopAbs import TopAbs_SOLID
  from OCP.TopoDS import TopoDS
  rdr = STEPControl_Reader()
  rdr.ReadFile(cand_path)
  rdr.TransferRoots()
  shape = rdr.OneShape()
  exp = TopExp_Explorer(shape, TopAbs_SOLID)
  idx = 0
  while exp.More():
    solid = TopoDS.Solid_s(exp.Current())
    stl_p = os.path.join(tmp, f"solid_{{idx}}.stl")
    BRepMesh_IncrementalMesh(solid, 0.05, False, 0.25, True)
    writer = StlAPI_Writer()
    if hasattr(writer, "ASCIIMode"):
      writer.ASCIIMode = False
    elif hasattr(writer, "SetASCIIMode"):
      writer.SetASCIIMode(False)
    writer.Write(solid, stl_p)
    meshes.append(trimesh.load(stl_p, force="mesh"))
    idx += 1
    exp.Next()
else:
  loaded = trimesh.load(cand_path, force="mesh")
  parts = loaded.split(only_watertight=False)
  meshes = parts if len(parts) > 1 else [loaded]

if len(meshes) < 2:
  res = {{
      "status": "ok",
      "total_solids": len(meshes),
      "all_bodies_retained": True,
      "escaped_count": 0,
      "escaped_bodies": [],
      "max_displacement_mm": 0.0,
      "note": "Single-solid part; multi-body retention test skipped.",
  }}
  with open({out_json!r}, "w", encoding="utf-8") as f:
    json.dump(res, f, indent=2)
  raise SystemExit(0)

if fixed_spec == "largest":
  vols = [abs(float(m.volume)) if m.is_volume else float(m.area) for m in meshes]
  fixed_set = {{int(np.argmax(vols))}}
else:
  fixed_set = set()
  for tok in fixed_spec.split(","):
    tok = tok.strip()
    if tok.isdigit():
      fixed_set.add(int(tok))
  if not fixed_set:
    fixed_set = {{0}}

xml_assets = []
xml_bodies = []
free_names = []
init_centers = {{}}
overall_min = np.array([1e9, 1e9, 1e9])
overall_max = np.array([-1e9, -1e9, -1e9])

for idx, mesh in enumerate(meshes):
  mesh = mesh.copy()
  mesh.apply_scale(0.001)
  bb = mesh.bounds
  overall_min = np.minimum(overall_min, bb[0])
  overall_max = np.maximum(overall_max, bb[1])
  com_m = mesh.center_mass if mesh.is_volume else mesh.centroid
  bname = f"solid_{{idx}}"
  init_centers[bname] = com_m.copy()

  hull_vol = max(float(mesh.convex_hull.volume), 1e-15)
  mesh_vol = abs(float(mesh.volume)) if mesh.is_volume else hull_vol
  is_convex = (mesh_vol / hull_vol) >= 0.97

  geom_elems = []
  if is_convex or not _HAS_COACD:
    m_name = f"m_{{idx}}_0"
    obj_p = os.path.join(tmp, f"{{m_name}}.stl")
    m_rel = mesh.copy()
    m_rel.apply_translation(-com_m)
    m_rel.export(obj_p)
    xml_assets.append(f'<mesh name="{{m_name}}" file="{{obj_p}}"/>')
    geom_elems.append(f'<geom type="mesh" mesh="{{m_name}}" condim="3" friction="0.15 0.005 0.0001"/>')
  else:
    cmesh = coacd.Mesh(mesh.vertices, mesh.faces)
    parts = coacd.run_coacd(cmesh, threshold=0.05, max_convex_hull=24, preprocess_mode="auto")
    for pidx, (vs, fs) in enumerate(parts):
      pm = trimesh.Trimesh(vertices=vs - com_m, faces=fs)
      m_name = f"m_{{idx}}_{{pidx}}"
      obj_p = os.path.join(tmp, f"{{m_name}}.stl")
      pm.export(obj_p)
      xml_assets.append(f'<mesh name="{{m_name}}" file="{{obj_p}}"/>')
      geom_elems.append(f'<geom type="mesh" mesh="{{m_name}}" condim="3" friction="0.15 0.005 0.0001"/>')

  is_fixed = idx in fixed_set
  joint_xml = "" if is_fixed else "<freejoint/>"
  if not is_fixed:
    free_names.append(bname)
  xml_bodies.append(
      f'<body name="{{bname}}" pos="{{com_m[0]:.6f}} {{com_m[1]:.6f}} {{com_m[2]:.6f}}">'
      + chr(10)
      + f'  {{joint_xml}}'
      + chr(10)
      + chr(10).join("  " + g for g in geom_elems)
      + chr(10)
      + "</body>"
  )

mjcf = (
    '<mujoco model="gemcad_physics_check">'
    + chr(10)
    + f'  <option timestep="0.001" gravity="{{grav[0]}} {{grav[1]}} {{grav[2]}}" integrator="implicitfast"/>'
    + chr(10)
    + "  <asset>"
    + chr(10)
    + chr(10).join("    " + a for a in xml_assets)
    + chr(10)
    + "  </asset>"
    + chr(10)
    + "  <worldbody>"
    + chr(10)
    + chr(10).join("    " + b for b in xml_bodies)
    + chr(10)
    + "  </worldbody>"
    + chr(10)
    + "</mujoco>"
)
model = mujoco.MjModel.from_xml_string(mjcf)
data = mujoco.MjData(model)
n_steps = max(1, int(duration_s / model.opt.timestep))
for _ in range(n_steps):
  mujoco.mj_step(model, data)

diag_mm = float(np.linalg.norm(overall_max - overall_min) * 1000.0)
per_body_mm = {{}}
escaped = []
margin_m = 0.002
for bname in free_names:
  bid = mujoco.mj_name2id(model, mujoco.mjtObj.mjOBJ_BODY, bname)
  pos_m = data.xpos[bid]
  disp_mm = float(np.linalg.norm(pos_m - init_centers[bname]) * 1000.0)
  out_of_box = bool(np.any(pos_m < (overall_min - margin_m)) or np.any(pos_m > (overall_max + margin_m)))
  if out_of_box or disp_mm > max(2.5, 0.15 * diag_mm):
    escaped.append(bname)
  per_body_mm[bname] = round(disp_mm, 3)

res = {{
    "status": "ok",
    "simulator": f"mujoco_{{mujoco.__version__}}" + ("_coacd" if _HAS_COACD else ""),
    "total_solids": len(meshes),
    "fixed_solid_indices": sorted(fixed_set),
    "gravity_mps2": grav,
    "duration_s": duration_s,
    "elapsed_s": round(time.time() - t0, 3),
    "all_bodies_retained": len(escaped) == 0,
    "escaped_count": len(escaped),
    "escaped_bodies": escaped,
    "max_displacement_mm": max(per_body_mm.values()) if per_body_mm else 0.0,
    "per_body_displacement_mm": per_body_mm,
}}
with open({out_json!r}, "w", encoding="utf-8") as f:
  json.dump(res, f, indent=2)
"""
    with tempfile.TemporaryDirectory(prefix="gemcad_mj_drv_") as drv_tmp:
      driver = os.path.join(drv_tmp, f"_mujoco_physics_driver_{call_uid}.py")
      with open(driver, "w", encoding="utf-8") as f:
        f.write(driver_code)
      proc, timeout_err = self.run_cmd_checked(
          [mj_py, driver],
          tool_name="mujoco_assembly_physics_check",
          cwd=drv_tmp,
          timeout_s=timeout_s,
          stage="mujoco_coacd_sim",
          remediation="Reduce simulation duration_s or solid count.",
      )
    if timeout_err is not None:
      return timeout_err
    assert proc is not None
    if proc.returncode != 0 or not os.path.isfile(out_json):
      return {
          "status": "error",
          "error": format_subprocess_error_message(
              "MuJoCo physics check failed.", proc.stderr, proc.stdout
          ),
      }
    with open(out_json, encoding="utf-8") as f:
      return json.load(f)

  def compare_brep_to_mesh(
      self,
      step_path: str = "",
      stl_path: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Computes universal 3D physical deviation between a B-Rep `.STEP` (or `.STL`) and a reference `.STL` mesh.

    Uses standard 3D `cKDTree` bidirectional surface point-cloud distances with
    zero shape-specific heuristics, reporting `surface_f1_1pct`,
    `chamfer_distance_mm`,
    `hausdorff_95_mm`, volume ratio, and the 3D coordinates `(x, y, z)` of the
    regions where the candidate has the largest excess or missing material.

    Args:
      step_path: Path to the candidate `.STEP` (or candidate `.STL`); defaults
        to `self.active_step_path`.
      stl_path: Path to the reference `.STL` mesh.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Dictionary with surface distance metrics, volume comparison, and spatial
      3D deviation coordinates.
    """
    cand_path = step_path or self.active_step_path or self.active_stl_path
    if not cand_path or not os.path.isfile(cand_path):
      return {
          "status": "error",
          "error": f"Candidate path not found: {cand_path!r}",
      }
    if not stl_path or not os.path.isfile(stl_path):
      return {
          "status": "error",
          "error": f"Reference STL path not found: {stl_path!r}",
      }

    py_bin = (
        self._find_python_with_module("trimesh")
        or self._find_python_with_module("scipy")
        or _default_python_fallback()
    )
    call_uid = uuid.uuid4().hex[:10]
    cmp_json = os.path.join(self.scratch_dir, f"_brep_mesh_cmp_{call_uid}.json")
    cmp_driver = os.path.join(
        self.scratch_dir, f"_brep_mesh_cmp_driver_{call_uid}.py"
    )
    tmp_cand_stl = os.path.join(
        self.scratch_dir, f"_tmp_cand_cmp_{call_uid}.stl"
    )
    cand_stl = (
        self.active_stl_path
        if (
            cand_path == self.active_step_path
            and self.active_stl_path
            and os.path.isfile(self.active_stl_path)
        )
        else cand_path
    )
    driver_code = textwrap.dedent(f"""\
        import json
        import os
        import numpy as np
        import trimesh
        from scipy.spatial import cKDTree

        cand_step = {cand_path!r}
        cand_stl = {cand_stl!r}
        ref_stl = {stl_path!r}

        if cand_stl.lower().endswith(".stl") and os.path.isfile(cand_stl):
          cm = trimesh.load_mesh(cand_stl, process=True)
        else:
          import build123d as bd
          sh = bd.import_step(cand_step)
          tmp_stl = {tmp_cand_stl!r}
          bd.export_stl(sh, tmp_stl)
          cm = trimesh.load_mesh(tmp_stl, process=True)

        gm = trimesh.load_mesh(ref_stl, process=True)
        c_vol = abs(float(cm.volume))
        g_vol = abs(float(gm.volume))

        pts_c, _ = trimesh.sample.sample_surface(cm, 20000)
        pts_g, _ = trimesh.sample.sample_surface(gm, 20000)
        d_c2g, _ = cKDTree(pts_g).query(pts_c, k=1)
        d_g2c, _ = cKDTree(pts_c).query(pts_g, k=1)

        diag = float(np.linalg.norm(gm.bounds[1] - gm.bounds[0]))
        tau_1 = max(0.05, 0.01 * diag)
        tau_2 = max(0.10, 0.02 * diag)

        def _f1(dc, dg, t):
          p = float(np.mean(dc <= t))
          r = float(np.mean(dg <= t))
          return (2.0 * p * r / (p + r)) if (p + r) > 0 else 0.0

        def _top_regions(pts, dists, thresh=0.5, k=5):
          mask = dists > thresh
          if not np.any(mask):
            return []
          bad_pts = pts[mask]
          bad_d = dists[mask]
          order = np.argsort(-bad_d)
          regions = []
          for idx in order:
            pt = bad_pts[idx]
            if all(np.linalg.norm(pt - np.array(r["xyz_mm"])) > max(3.0, 0.08 * diag) for r in regions):
              regions.append({{
                  "xyz_mm": [round(float(pt[0]), 2), round(float(pt[1]), 2), round(float(pt[2]), 2)],
                  "surface_deviation_mm": round(float(bad_d[idx]), 3),
              }})
              if len(regions) >= k:
                break
          return regions

        vol_err_pct = (100.0 * (c_vol - g_vol) / g_vol) if g_vol > 1e-6 else 0.0
        vol_ratio = (min(c_vol, g_vol) / max(c_vol, g_vol)) if max(c_vol, g_vol) > 1e-6 else 0.0
        f1_1pct = round(_f1(d_c2g, d_g2c, tau_1), 4)
        f1_1mm = round(_f1(d_c2g, d_g2c, 1.0), 4)
        out = {{
            "status": "ok",
            "candidate_volume_mm3": round(c_vol, 2),
            "reference_mesh_volume_mm3": round(g_vol, 2),
            "volume_delta_pct": round(vol_err_pct, 2),
            "volume_ratio": round(vol_ratio, 4),
            "candidate_bbox_mm": [[round(float(x), 3) for x in cm.bounds[0]], [round(float(x), 3) for x in cm.bounds[1]]],
            "reference_bbox_mm": [[round(float(x), 3) for x in gm.bounds[0]], [round(float(x), 3) for x in gm.bounds[1]]],
            "surface_f1_1pct": f1_1pct,
            "surface_f1_2pct": round(_f1(d_c2g, d_g2c, tau_2), 4),
            "surface_f1_05mm": round(_f1(d_c2g, d_g2c, 0.5), 4),
            "f_score_1mm": f1_1mm,
            "chamfer_distance_mm": round(float(0.5 * (np.mean(d_c2g) + np.mean(d_g2c))), 4),
            "hausdorff_95_mm": round(float(max(np.percentile(d_c2g, 95), np.percentile(d_g2c, 95))), 4),
            "hausdorff_max_mm": round(float(max(np.max(d_c2g), np.max(d_g2c))), 4),
            "largest_excess_surface_regions_mm": _top_regions(pts_c, d_c2g),
            "largest_missing_surface_regions_mm": _top_regions(pts_g, d_g2c),
        }}
        with open({cmp_json!r}, "w", encoding="utf-8") as wf:
          json.dump(out, wf)
        """)
    pathlib.Path(cmp_driver).write_text(driver_code, encoding="utf-8")
    proc, timeout_err = self.run_cmd_checked(
        [py_bin, cmp_driver],
        tool_name="compare_brep_to_mesh",
        timeout_s=timeout_s,
    )
    if timeout_err is not None:
      return timeout_err
    assert proc is not None
    if proc.returncode == 0 and os.path.isfile(cmp_json):
      return json.loads(pathlib.Path(cmp_json).read_text(encoding="utf-8"))
    return {
        "status": "error",
        "stderr": proc.stderr[-1000:],
        "error": format_subprocess_error_message(
            "Failed to compare B-Rep to reference mesh.",
            proc.stderr,
            proc.stdout,
        ),
    }

  def inspect_drawing_or_mesh_context(
      self,
      file_path: str,
      output_dir: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Format-agnostic inspector for engineering drawings (`.pdf`, `.png`) and 3D meshes (`.stl`).

    For `.pdf` or raster drawings: renders high-DPI full-sheet PNGs plus 4
    overlapping
    quadrant zoom crops (`top_left`, `top_right`, `bottom_left`, `bottom_right`)
    so multimodal VLMs clearly read small callouts and section views, and
    extracts
    any selectable PDF text spans with normalized `(x_norm, y_norm)`
    coordinates.
    For `.stl` meshes: computes bounding box, volume, and multi-axis
    cross-section
    area/loop profiles across X, Y, and Z (using `trimesh` + `shapely` with a
    pure-NumPy fallback).

    Args:
      file_path: Path to `.pdf`, `.png`, `.jpg`, or `.stl` file.
      output_dir: Optional directory for rendered quadrant crops or slice views;
        defaults to `self.scratch_dir`.
      timeout_s: Optional explicit timeout in seconds (`None` or `<= 0` leaves
        execution unbounded).

    Returns:
      Structured inspection dictionary with rendered image paths and extracted
      facts.
    """
    if not file_path or not os.path.isfile(file_path):
      return {"status": "error", "error": f"File not found: {file_path!r}"}
    out_dir = output_dir or self.scratch_dir
    os.makedirs(out_dir, exist_ok=True)
    ext_hint = os.path.splitext(file_path)[1].lower()
    if ext_hint == ".pdf":
      py_bin = (
          self._find_python_with_module("pypdfium2")
          or self._find_python_with_module("pypdf")
          or self._find_python_with_module("trimesh")
          or _default_python_fallback()
      )
    else:
      py_bin = (
          self._find_python_with_module("trimesh")
          or self._find_python_with_module("pypdf")
          or _default_python_fallback()
      )
    call_uid = uuid.uuid4().hex[:10]
    ctx_json = os.path.join(out_dir, f"_ctx_inspect_{call_uid}.json")
    ctx_driver = os.path.join(out_dir, f"_ctx_inspect_driver_{call_uid}.py")
    resolved_pdftoppm_bin = (
        (safe_which("pdftoppm") or "") if ext_hint == ".pdf" else ""
    )
    resolved_pdfinfo_bin = (
        (safe_which("pdfinfo") or "") if ext_hint == ".pdf" else ""
    )
    driver_code = textwrap.dedent(f"""\
        import glob
        import json
        import os
        import re
        import shutil
        import subprocess
        try:
          import numpy as np
        except ImportError:
          np = None

        fpath = {file_path!r}
        out_dir = {out_dir!r}
        ext = os.path.splitext(fpath)[1].lower()
        res = {{"status": "ok", "file_path": fpath, "extension": ext, "rendered_images": []}}

        def _make_quadrant_crops(pil_img, prefix):
          w, h = pil_img.size
          mx, my = int(w * 0.58), int(h * 0.58)
          ox, oy = int(w * 0.42), int(h * 0.42)
          boxes = [
              ("left_half", (int(w * 0.02), int(h * 0.03), mx, int(h * 0.92))),
              ("right_half", (ox, int(h * 0.03), int(w * 0.98), int(h * 0.92))),
              ("top_left", (0, 0, mx, my)),
              ("top_right", (ox, 0, w, my)),
              ("bottom_left", (0, oy, mx, h)),
              ("bottom_right", (ox, oy, w, h)),
          ]
          crops = []
          for name, box in boxes:
            cp = os.path.join(out_dir, f"{{prefix}}_{{name}}.png")
            c_im = pil_img.crop(box)
            if max(c_im.size) > 1400:
              c_im.thumbnail((1400, 1400))
            c_im.save(cp)
            crops.append(cp)
          return crops

        if ext == ".pdf":
          try:
            import warnings
            warnings.filterwarnings("ignore")
            try:
              from PIL import Image
            except ImportError:
              Image = None

            pdf_warnings = []
            text_backend = ""
            render_backend = ""
            page_count = 0
            pypdf_reader = None
            pdfium_doc = None

            try:
              from pypdf import PdfReader
              pypdf_reader = PdfReader(fpath)
              page_count = len(pypdf_reader.pages)
              text_backend = "pypdf"
            except Exception as exc:
              pdf_warnings.append(f"pypdf unavailable: {{exc}}")

            try:
              import pypdfium2 as pdfium
              pdfium_doc = pdfium.PdfDocument(fpath)
              if page_count == 0:
                page_count = len(pdfium_doc)
              render_backend = "pypdfium2"
              if not text_backend:
                text_backend = "pypdfium2"
            except Exception as exc:
              pdf_warnings.append(f"pypdfium2 unavailable: {{exc}}")

            pdftoppm_bin = {resolved_pdftoppm_bin!r}
            ppm_prefetched = {{}}
            if pdfium_doc is None and pdftoppm_bin:
              if page_count == 0:
                pdfinfo_bin = {resolved_pdfinfo_bin!r}
                if pdfinfo_bin:
                  info_proc = subprocess.run(
                      [pdfinfo_bin, fpath],
                      stdin=subprocess.DEVNULL,
                      capture_output=True,
                      text=True,
                      encoding="utf-8",
                      errors="replace",
                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                      check=False,
                  )
                  m_pages = re.search(r"^Pages:\\s*(\\d+)", info_proc.stdout or "", re.MULTILINE)
                  if m_pages:
                    page_count = int(m_pages.group(1))
                if page_count == 0:
                  ppm_base = os.path.join(out_dir, f"_pdf_ppm_probe_{call_uid}")
                  subprocess.run(
                      [pdftoppm_bin, "-png", "-r", "220", "-f", "1", "-l", "3", fpath, ppm_base],
                      stdin=subprocess.DEVNULL,
                      capture_output=True,
                      text=True,
                      encoding="utf-8",
                      errors="replace",
                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                      check=False,
                  )
                  ppm_files = sorted(glob.glob(f"{{ppm_base}}-*.png"))
                  for idx_f, ppm_path in enumerate(ppm_files[:3]):
                    dst_png = os.path.join(out_dir, f"pdf_page_{{idx_f+1}}_full.png")
                    os.replace(ppm_path, dst_png)
                    ppm_prefetched[idx_f] = dst_png
                  page_count = len(ppm_prefetched)
              render_backend = "pdftoppm"

            res["page_count"] = page_count
            res["pdf_text_backend"] = text_backend
            res["pdf_render_backend"] = render_backend
            pages_info = []
            try:
              for p_idx in range(min(page_count, 3)):
                pw, ph = 612.0, 792.0
                x0, y0 = 0.0, 0.0
                text_spans = []

                if pypdf_reader is not None and p_idx < len(pypdf_reader.pages):
                  p_obj = pypdf_reader.pages[p_idx]
                  mb = getattr(p_obj, "mediabox", None)
                  if mb is not None:
                    x0 = float(mb.left)
                    y0 = float(mb.bottom)
                    pw = max(1.0, float(mb.width))
                    ph = max(1.0, float(mb.height))

                  def _collect_span(text, cm, tm, font_dict, font_size):
                    del font_dict, font_size
                    txt = " ".join(str(text).split())
                    if not txt:
                      return
                    try:
                      tx = float(tm[4]) * float(cm[0]) + float(tm[5]) * float(cm[2]) + float(cm[4])
                      ty = float(tm[4]) * float(cm[1]) + float(tm[5]) * float(cm[3]) + float(cm[5])
                      xn = round((tx - x0) / pw, 3)
                      yn = round(1.0 - (ty - y0) / ph, 3)
                    except Exception:
                      xn, yn = 0.5, 0.5
                    if 0.02 <= xn <= 0.98 and 0.02 <= yn <= 0.98:
                      text_spans.append({{
                          "text": txt,
                          "x_norm": xn,
                          "y_norm": yn,
                      }})

                  try:
                    p_obj.extract_text(visitor_text=_collect_span)
                  except TypeError:
                    pass
                  if not text_spans:
                    plain_text = p_obj.extract_text() or ""
                    lines = [" ".join(ln.split()) for ln in plain_text.splitlines() if ln.strip()]
                    for ln_i, txt in enumerate(lines[:250]):
                      yn = round(0.05 + 0.90 * (ln_i + 0.5) / max(1, len(lines)), 3)
                      text_spans.append({{"text": txt, "x_norm": 0.5, "y_norm": yn}})

                full_png = ""
                q_crops = []
                pil_im = None
                if pdfium_doc is not None and p_idx < len(pdfium_doc):
                  pdfium_page = pdfium_doc[p_idx]
                  try:
                    if pypdf_reader is None:
                      sz = pdfium_page.get_size()
                      pw = max(1.0, float(sz[0]))
                      ph = max(1.0, float(sz[1]))
                    if not text_spans and hasattr(pdfium_page, "get_textpage"):
                      tp = pdfium_page.get_textpage()
                      try:
                        raw_txt = tp.get_text_range() if hasattr(tp, "get_text_range") else ""
                      finally:
                        if hasattr(tp, "close"):
                          tp.close()
                      lines = [" ".join(ln.split()) for ln in str(raw_txt).splitlines() if ln.strip()]
                      for ln_i, txt in enumerate(lines[:250]):
                        yn = round(0.05 + 0.90 * (ln_i + 0.5) / max(1, len(lines)), 3)
                        text_spans.append({{"text": txt, "x_norm": 0.5, "y_norm": yn}})
                    bitmap = pdfium_page.render(scale=220.0 / 72.0)
                    try:
                      pil_im = bitmap.to_pil()
                      full_png = os.path.join(out_dir, f"pdf_page_{{p_idx+1}}_full.png")
                      pil_im.save(full_png)
                    finally:
                      if hasattr(bitmap, "close"):
                        bitmap.close()
                  finally:
                    if hasattr(pdfium_page, "close"):
                      pdfium_page.close()
                elif p_idx in ppm_prefetched:
                  full_png = ppm_prefetched[p_idx]
                elif pdftoppm_bin:
                  ppm_prefix = os.path.join(out_dir, f"pdf_page_{{p_idx+1}}_full")
                  ppm_proc = subprocess.run(
                      [
                          pdftoppm_bin,
                          "-png",
                          "-r",
                          "220",
                          "-f",
                          str(p_idx + 1),
                          "-l",
                          str(p_idx + 1),
                          "-singlefile",
                          fpath,
                          ppm_prefix,
                      ],
                      stdin=subprocess.DEVNULL,
                      capture_output=True,
                      text=True,
                      encoding="utf-8",
                      errors="replace",
                      creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                      check=False,
                  )
                  cand_png = f"{{ppm_prefix}}.png"
                  if ppm_proc.returncode == 0 and os.path.isfile(cand_png):
                    full_png = cand_png
                  else:
                    pdf_warnings.append(
                        f"pdftoppm failed on page {{p_idx+1}}: {{(ppm_proc.stderr or '').strip()}}"
                    )

                if full_png and os.path.isfile(full_png):
                  res["rendered_images"].append(full_png)
                  if pil_im is None and Image is not None:
                    pil_im = Image.open(full_png)
                  if pil_im is not None:
                    q_crops = _make_quadrant_crops(pil_im, f"pdf_page_{{p_idx+1}}")
                    res["rendered_images"].extend(q_crops)
                    if hasattr(pil_im, "close"):
                      pil_im.close()

                pages_info.append({{
                    "page": p_idx + 1,
                    "size_pt": [round(pw, 1), round(ph, 1)],
                    "full_png": full_png,
                    "quadrant_crops": q_crops,
                    "quadrant_crop_paths": q_crops,
                    "selectable_text_count": len(text_spans),
                    "selectable_text_spans": text_spans[:250],
                    "selectable_text_tokens": text_spans[:250],
                }})
            finally:
              if pdfium_doc is not None and hasattr(pdfium_doc, "close"):
                pdfium_doc.close()

            res["pages"] = pages_info
            if not text_backend and not render_backend:
              res["pdf_warning"] = (
                  "No permissive PDF library available (install pypdf and pypdfium2, or pdftoppm). "
                  + "; ".join(pdf_warnings)
              )
            elif pdf_warnings and (not text_backend or not render_backend):
              res["pdf_warning"] = "; ".join(pdf_warnings)
          except Exception as e:
            res["pdf_warning"] = str(e)
        elif ext in (".png", ".jpg", ".jpeg"):
          try:
            from PIL import Image
            im = Image.open(fpath)
            res["image_size_px"] = list(im.size)
            res["rendered_images"].extend(_make_quadrant_crops(im, os.path.splitext(os.path.basename(fpath))[0]))
          except Exception as e:
            res["image_warning"] = str(e)
        elif ext == ".stl":
          import trimesh
          m = trimesh.load_mesh(fpath, process=True)
          bmin, bmax = m.bounds[0], m.bounds[1]
          res["is_watertight"] = bool(m.is_watertight)
          res["volume_mm3"] = round(float(m.volume), 3)
          res["surface_area_mm2"] = round(float(m.area), 3)
          res["bounding_box_mm"] = {{
              "xmin": round(float(bmin[0]), 3), "ymin": round(float(bmin[1]), 3), "zmin": round(float(bmin[2]), 3),
              "xmax": round(float(bmax[0]), 3), "ymax": round(float(bmax[1]), 3), "zmax": round(float(bmax[2]), 3),
              "size_xyz": [round(float(bmax[i] - bmin[i]), 3) for i in range(3)],
          }}
          # General-purpose planar face clustering from mesh triangle normals
          planar_clusters = []
          try:
            fnorm = m.face_normals
            farea = m.area_faces
            fcent = m.triangles_center
            rn = np.round(fnorm, 2)
            un, inv = np.unique(rn, axis=0, return_inverse=True)
            for idx_u in range(len(un)):
              mask = inv == idx_u
              if float(farea[mask].sum()) > 5.0:
                nm = (fnorm[mask] * farea[mask, None]).sum(axis=0)
                nlen = float(np.linalg.norm(nm))
                if nlen > 1e-9:
                  nm = nm / nlen
                  dv = fcent[mask] @ nm
                  for dr in np.unique(np.round(dv, 1)):
                    dm = np.abs(dv - dr) < 0.15
                    sa = float(farea[mask][dm].sum())
                    if sa > 5.0:
                      v_pts = m.vertices[np.unique(m.faces[mask][dm])]
                      planar_clusters.append({{
                          "area_mm2": round(sa, 2),
                          "normal": [round(float(x), 3) for x in nm],
                          "plane_offset_d": round(float(np.median(dv[dm])), 3),
                          "bbox_min": [round(float(x), 3) for x in v_pts.min(axis=0)],
                          "bbox_max": [round(float(x), 3) for x in v_pts.max(axis=0)],
                      }})
            planar_clusters.sort(key=lambda x: -x["area_mm2"])
          except Exception:
            pass
          res["planar_faces_top25"] = planar_clusters[:25]
          # General-purpose cylindrical/fillet surface detection from 2D vertex circumcircles
          cyl_clusters = []
          try:
            fnorm = m.face_normals
            adj = m.face_adjacency
            for ax_i, ax_name in ((0, "X"), (1, "Y"), (2, "Z")):
              perp = np.abs(fnorm[:, ax_i]) < 0.01
              pairs = adj[perp[adj[:, 0]] & perp[adj[:, 1]]]
              if len(pairs) == 0:
                continue
              f1, f2 = pairs[:, 0], pairs[:, 1]
              n1 = np.delete(fnorm[f1], ax_i, axis=1)
              n2 = np.delete(fnorm[f2], ax_i, axis=1)
              cross = n1[:, 0] * n2[:, 1] - n1[:, 1] * n2[:, 0]
              curved = (np.abs(cross) > 0.002) & (np.abs(cross) < 0.85)
              f1, f2 = f1[curved], f2[curved]
              votes, fpairs = [], []
              for fa, fb in zip(f1, f2):
                va = np.delete(m.vertices[m.faces[fa]], ax_i, axis=1)
                vb = np.delete(m.vertices[m.faces[fb]], ax_i, axis=1)
                all_v = np.vstack([va, vb])
                _, u_idx = np.unique(np.round(all_v, 3), axis=0, return_index=True)
                pts = all_v[u_idx]
                if len(pts) == 3:
                  (ax, ay), (bx, by), (cx, cy) = pts[0], pts[1], pts[2]
                  d = 2.0 * (ax * (by - cy) + bx * (cy - ay) + cx * (ay - by))
                  if abs(d) > 1e-7:
                    ux = ((ax*ax + ay*ay)*(by - cy) + (bx*bx + by*by)*(cy - ay) + (cx*cx + cy*cy)*(ay - by)) / d
                    uy = ((ax*ax + ay*ay)*(cx - bx) + (bx*bx + by*by)*(ax - cx) + (cx*cx + cy*cy)*(bx - ax)) / d
                    r = float(np.hypot(ax - ux, ay - uy))
                    if 0.2 <= r <= 300.0:
                      votes.append([ux, uy, r])
                      fpairs.append((fa, fb))
              if votes:
                v_arr = np.array(votes)
                unq, counts = np.unique(np.round(v_arr, 1), axis=0, return_counts=True)
                for idx_u in np.argsort(-counts):
                  if counts[idx_u] < 2:
                    break
                  u = unq[idx_u]
                  mask = np.linalg.norm(v_arr - u, axis=1) < 0.25
                  c_med = np.median(v_arr[mask, :2], axis=0)
                  r_med = float(np.median(v_arr[mask, 2]))
                  if any(c["axis"] == ax_name and np.linalg.norm(c_med - np.array(c["center_2d"])) < 0.3 and abs(r_med - c["radius_mm"]) < 0.25 for c in cyl_clusters):
                    continue
                  f_ids = np.unique([f for i, fp in enumerate(fpairs) if mask[i] for f in fp])
                  v_pts = m.vertices[np.unique(m.faces[f_ids])]
                  cyl_clusters.append({{
                      "axis": ax_name,
                      "plane_axes_2d": [a for j, a in enumerate(["X", "Y", "Z"]) if j != ax_i],
                      "center_2d": [round(float(c_med[0]), 3), round(float(c_med[1]), 3)],
                      "radius_mm": round(r_med, 3),
                      "diameter_mm": round(2.0 * r_med, 3),
                      "span_min_mm": round(float(v_pts[:, ax_i].min()), 3),
                      "span_max_mm": round(float(v_pts[:, ax_i].max()), 3),
                      "support_facets": int(np.sum(mask)),
                  }})
            cyl_clusters.sort(key=lambda x: -x["support_facets"])
          except Exception:
            pass
          res["cylindrical_surfaces_top15"] = cyl_clusters[:15]
          # General-purpose orthogonal 2D silhouettes (XY, YZ, XZ) + slice waypoints
          orth_silhouettes = {{}}
          slices = []
          try:
            from shapely.geometry import Polygon as ShapelyPolygon
            from shapely.ops import unary_union
          except Exception:
            ShapelyPolygon = None
            unary_union = None
          for ax_i, ax_name in enumerate(["X", "Y", "Z"]):
            span = float(bmax[ax_i] - bmin[ax_i])
            if span <= 1e-4:
              continue
            plane_names = [a for j, a in enumerate(["X", "Y", "Z"]) if j != ax_i]
            plane_tag = "".join(plane_names)
            normal = [0.0, 0.0, 0.0]
            normal[ax_i] = 1.0
            axis_polys = []
            for frac in (0.04, 0.10, 0.20, 0.30, 0.40, 0.50, 0.60, 0.70, 0.80, 0.90, 0.96):
              coord = float(bmin[ax_i] + frac * span)
              origin = [0.0, 0.0, 0.0]
              origin[ax_i] = coord
              try:
                sec = m.section(plane_origin=origin, plane_normal=normal)
                if sec is not None and len(sec.vertices) >= 3:
                  v2 = np.delete(sec.vertices, ax_i, axis=1)
                  s_min = [round(float(x), 3) for x in v2.min(axis=0)]
                  s_max = [round(float(x), 3) for x in v2.max(axis=0)]
                  area_val = 0.0
                  n_loops = len(sec.discrete)
                  loop_summaries = []
                  ext_waypoints = []
                  for loop_3d in sec.discrete:
                    lp = np.delete(loop_3d, ax_i, axis=1)
                    if len(lp) >= 4:
                      c2 = lp.mean(axis=0)
                      radii = np.linalg.norm(lp - c2, axis=1)
                      r_mean = float(radii.mean())
                      r_std = float(radii.std())
                      l_min = [round(float(x), 2) for x in lp.min(axis=0)]
                      l_max = [round(float(x), 2) for x in lp.max(axis=0)]
                      lsum = {{"bounds_2d_min": l_min, "bounds_2d_max": l_max}}
                      if r_mean > 0.25 and (r_std / max(r_mean, 1e-6)) < 0.06:
                        lsum["circle_fit"] = {{
                            "center_2d": [round(float(c2[0]), 3), round(float(c2[1]), 3)],
                            "radius_mm": round(r_mean, 3),
                            "diameter_mm": round(2.0 * r_mean, 3),
                        }}
                      loop_summaries.append(lsum)
                  try:
                    s2d, T_mat = sec.to_2D()
                    area_val = round(float(s2d.area), 2)
                    n_loops = len(s2d.polygons_full)
                    if ShapelyPolygon is not None:
                      for p_poly in s2d.polygons_full:
                        ext_3d = trimesh.transformations.transform_points(
                            np.hstack([np.array(p_poly.exterior.coords), np.zeros((len(p_poly.exterior.coords), 1))]),
                            T_mat,
                        )
                        ext_2d = np.delete(ext_3d, ax_i, axis=1)
                        sp = ShapelyPolygon(ext_2d)
                        if sp.is_valid and sp.area > 0.5:
                          axis_polys.append(sp)
                          if frac in (0.10, 0.25, 0.50, 0.75, 0.90) and len(ext_waypoints) < 2:
                            simp = sp.simplify(0.20, preserve_topology=True)
                            ext_waypoints.append([[round(float(u), 2), round(float(v), 2)] for u, v in list(simp.exterior.coords)[:-1]][:28])
                  except Exception:
                    for loop_3d in sec.discrete:
                      lp = np.delete(loop_3d, ax_i, axis=1)
                      if len(lp) >= 3:
                        area_val += 0.5 * abs(float(np.sum(lp[:-1, 0] * lp[1:, 1] - lp[1:, 0] * lp[:-1, 1])))
                    area_val = round(area_val, 2)
                  if frac in (0.10, 0.25, 0.50, 0.75, 0.90):
                    s_entry = {{
                        "axis": ax_name,
                        "plane_axes_2d": plane_names,
                        "coord_mm": round(coord, 3),
                        "area_mm2": area_val,
                        "num_loops": n_loops,
                        "bounds_2d_min": s_min,
                        "bounds_2d_max": s_max,
                        "loops": loop_summaries[:8],
                    }}
                    if ext_waypoints:
                      s_entry["exterior_waypoints_2d"] = ext_waypoints[0] if len(ext_waypoints) == 1 else ext_waypoints
                    slices.append(s_entry)
              except Exception:
                pass
            if unary_union is not None and axis_polys:
              try:
                sil = unary_union(axis_polys).simplify(0.15, preserve_topology=True)
                if hasattr(sil, "exterior"):
                  orth_silhouettes[plane_tag] = {{
                      "projection_axes_2d": plane_names,
                      "extrusion_axis": ax_name,
                      "extrusion_span_mm": [round(float(bmin[ax_i]), 3), round(float(bmax[ax_i]), 3)],
                      "area_mm2": round(float(sil.area), 2),
                      "waypoints_2d": [[round(float(u), 2), round(float(v), 2)] for u, v in list(sil.exterior.coords)[:-1]][:40],
                  }}
              except Exception:
                pass
          res["orthogonal_silhouettes"] = orth_silhouettes
          res["principal_slices"] = slices
          res["slice_profiles"] = slices
        elif ext in (".step", ".stp"):
          from build123d import GeomType, import_step
          shape = import_step(fpath)
          solids = list(shape.solids()) if hasattr(shape, "solids") else []
          faces = list(shape.faces()) if hasattr(shape, "faces") else []
          edges = list(shape.edges()) if hasattr(shape, "edges") else []
          bb = shape.bounding_box()
          res["solid_count"] = len(solids)
          res["face_count"] = len(faces)
          res["edge_count"] = len(edges)
          res["volume_mm3"] = round(float(shape.volume), 3) if hasattr(shape, "volume") else 0.0
          res["surface_area_mm2"] = round(float(shape.area), 3) if hasattr(shape, "area") else 0.0
          res["bounding_box_mm"] = {{
              "xmin": round(float(bb.min.X), 3), "ymin": round(float(bb.min.Y), 3), "zmin": round(float(bb.min.Z), 3),
              "xmax": round(float(bb.max.X), 3), "ymax": round(float(bb.max.Y), 3), "zmax": round(float(bb.max.Z), 3),
              "size_xyz": [round(float(bb.size.X), 3), round(float(bb.size.Y), 3), round(float(bb.size.Z), 3)],
          }}
          planar_faces = []
          cyl_faces = []
          for f_obj in faces:
            try:
              gt = f_obj.geom_type
              fbb = f_obj.bounding_box()
              fc = f_obj.center()
              fa = float(f_obj.area)
              fbounds = {{
                  "xmin": round(float(fbb.min.X), 3), "ymin": round(float(fbb.min.Y), 3), "zmin": round(float(fbb.min.Z), 3),
                  "xmax": round(float(fbb.max.X), 3), "ymax": round(float(fbb.max.Y), 3), "zmax": round(float(fbb.max.Z), 3),
              }}
              if gt == GeomType.PLANE:
                n = f_obj.normal_at()
                planar_faces.append({{
                    "area_mm2": round(fa, 2),
                    "normal": [round(float(n.X), 3), round(float(n.Y), 3), round(float(n.Z), 3)],
                    "center": [round(float(fc.X), 3), round(float(fc.Y), 3), round(float(fc.Z), 3)],
                    "bounds": fbounds,
                }})
              elif gt == GeomType.CYLINDER:
                rad = getattr(f_obj, "radius", None)
                ax = f_obj.axis_at() if hasattr(f_obj, "axis_at") else None
                cyl_faces.append({{
                    "area_mm2": round(fa, 2),
                    "radius_mm": round(float(rad), 4) if rad is not None else None,
                    "center": [round(float(fc.X), 3), round(float(fc.Y), 3), round(float(fc.Z), 3)],
                    "axis": [round(float(ax.direction.X), 3), round(float(ax.direction.Y), 3), round(float(ax.direction.Z), 3)] if ax is not None else None,
                    "bounds": fbounds,
                }})
            except Exception:
              pass
          planar_faces.sort(key=lambda x: x["area_mm2"], reverse=True)
          cyl_faces.sort(key=lambda x: x["area_mm2"], reverse=True)
          res["planar_faces_top25"] = planar_faces[:25]
          res["cylindrical_surfaces_top25"] = cyl_faces[:25]

        with open({ctx_json!r}, "w", encoding="utf-8") as wf:
          json.dump(res, wf)
        """)
    pathlib.Path(ctx_driver).write_text(driver_code, encoding="utf-8")
    proc, timeout_err = self.run_cmd_checked(
        [py_bin, ctx_driver],
        tool_name="inspect_drawing_or_mesh_context",
        timeout_s=timeout_s,
    )
    if timeout_err is not None:
      return timeout_err
    assert proc is not None
    if proc.returncode == 0 and os.path.isfile(ctx_json):
      return json.loads(pathlib.Path(ctx_json).read_text(encoding="utf-8"))
    return {
        "status": "error",
        "stderr": proc.stderr[-1000:],
        "error": format_subprocess_error_message(
            f"Failed to inspect context file {file_path!r}.",
            proc.stderr,
            proc.stdout,
        ),
    }

  def openscad_build_and_render(
      self,
      scad_code: str = "",
      output_stl_name: str = "scad_model.stl",
      output_stl_path: str = "",
      output_png_path: str = "",
      scad_path: str = "",
      working_dir: str = "",
      timeout_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Compiles parametric OpenSCAD (`.scad`) code to `.STL`/`.OFF` and renders 4 views.

    Args:
      scad_code: OpenSCAD CSG source code (alternative to `scad_path`).
      output_stl_name: Filename for the compiled `.STL` mesh.
      output_stl_path: Optional explicit output `.STL` path.
      output_png_path: Optional explicit output `.PNG` path.
      scad_path: Optional path to a workspace `.scad` file to compile in-place
        (preserves relative `use`/`include` library resolution and defaults
        `working_dir` to the `.scad` file's parent directory).
      working_dir: Optional working directory for OpenSCAD subprocess execution.
      timeout_s: Optional execution timeout in seconds.

    Returns:
      Dictionary with `.scad`, `.stl`, `.off`, 4-angle `.png` render paths, and
      exact mesh volume, surface area, bounding box, and manifold verification.
    """
    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=scad_code,
        file_path=scad_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="openscad_build_and_render",
        inline_param_name="scad_code",
        file_param_name="scad_path",
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    scad_code = resolved_in.text
    resolved_scad_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir

    openscad_bin = _discover_openscad_binary()
    if not openscad_bin:
      return self._unavailable_response(
          "openscad_build_and_render",
          "openscad",
          "OpenSCAD CLI (`openscad`) is not installed on this host.",
      )

    stl_path = _resolve_safe_output_path(
        output_stl_path,
        default_name=output_stl_name or "scad_model.stl",
        scratch_dir=self.scratch_dir,
        working_dir=eff_working_dir,
    )
    os.makedirs(os.path.dirname(os.path.abspath(stl_path)), exist_ok=True)
    stem = os.path.splitext(stl_path)[0]
    off_path = f"{stem}.off"
    if resolved_scad_path:
      # Execute the workspace .scad file in-place so OpenSCAD `use`/`include`
      # directives resolve relative to the user's workspace directory.
      target_scad_path = resolved_scad_path
    else:
      target_scad_path = f"{stem}.scad"
      pathlib.Path(target_scad_path).write_text(scad_code, encoding="utf-8")

    scad_total_budget_s = _resolve_tool_watchdog(timeout_s, 840.0)
    scad_deadline = time.monotonic() + scad_total_budget_s

    def _remaining_scad_budget(cap_s: float | None = None) -> float:
      rem = max(0.0, scad_deadline - time.monotonic())
      return min(rem, cap_s) if cap_s is not None else rem

    proc_stl, timeout_err = self.run_cmd_checked(
        [
            openscad_bin,
            "--export-format",
            "binstl",
            "-o",
            stl_path,
            target_scad_path,
        ],
        tool_name="openscad_build_and_render",
        cwd=eff_working_dir,
        timeout_s=max(1.0, _remaining_scad_budget()),
        stage="openscad_stl_export",
        remediation=(
            "Reduce $fn/$fa/$fs tessellation density in the SCAD script."
        ),
    )
    if timeout_err is not None:
      return timeout_err
    assert proc_stl is not None
    scad_warnings: list[str] = []
    if proc_stl.returncode != 0 or not os.path.isfile(stl_path):
      rem_fb = _remaining_scad_budget()
      if rem_fb < min(5.0, scad_total_budget_s * 0.25):
        return {
            "status": "error",
            "tool": "openscad_build_and_render",
            "timed_out": True,
            "error_code": "timeout",
            "stage": "openscad_stl_export_fallback",
            "timeout_s": round(scad_total_budget_s, 2),
            "error": (
                "OpenSCAD build budget"
                f" ({scad_total_budget_s:.1f}s) exhausted before fallback STL"
                " export."
            ),
            "remediation": (
                "Reduce $fn/$fa/$fs tessellation density or pass a larger"
                " `timeout_s`."
            ),
        }
      proc_stl, timeout_err2 = self.run_cmd_checked(
          [openscad_bin, "-o", stl_path, target_scad_path],
          tool_name="openscad_build_and_render",
          cwd=eff_working_dir,
          timeout_s=rem_fb,
          stage="openscad_stl_export_fallback",
      )
      if timeout_err2 is not None:
        return timeout_err2
      assert proc_stl is not None
    if proc_stl.returncode != 0 or not os.path.isfile(stl_path):
      return {
          "status": "error",
          "tool": "openscad_build_and_render",
          "exit_code": proc_stl.returncode,
          "stdout": proc_stl.stdout[-2000:],
          "stderr": proc_stl.stderr[-2000:],
          "error": format_subprocess_error_message(
              "OpenSCAD CSG compilation to STL failed.",
              proc_stl.stderr,
              proc_stl.stdout,
          ),
      }

    rem_off = _remaining_scad_budget()
    if rem_off >= 5.0:
      _, off_timeout_err = self.run_cmd_checked(
          [openscad_bin, "-o", off_path, target_scad_path],
          tool_name="openscad_build_and_render",
          cwd=eff_working_dir,
          timeout_s=rem_off,
          stage="openscad_off_export",
      )
      if off_timeout_err is not None:
        if off_timeout_err.get("cancelled"):
          return off_timeout_err
        scad_warnings.append(
            "Skipped optional .off export after timeout:"
            f" {off_timeout_err.get('error', 'timed out')}"
        )

    camera_angles = {
        "iso": "0,0,0,55,0,25,0",
        "front": "0,0,0,90,0,0,0",
        "top": "0,0,0,0,0,0,0",
        "right": "0,0,0,90,0,90,0",
    }
    native_view_pngs: dict[str, str] = {}
    parsed_view_to = _normalize_optional_timeout(timeout_s, minimum_s=0.1)
    view_timeout_s = (
        min(parsed_view_to, 20.0) if parsed_view_to is not None else 20.0
    )
    for view_name, cam_spec in camera_angles.items():
      rem_view = _remaining_scad_budget(view_timeout_s)
      if rem_view < 2.0:
        break
      out_vpng = f"{stem}_{view_name}.png"
      raw_cmd = [
          openscad_bin,
          "--autocenter",
          "--viewall",
          "--imgsize=800,600",
          f"--camera={cam_spec}",
          "-o",
          out_vpng,
          target_scad_path,
      ]
      wrapped_cmd, gui_env = _wrap_headless_gui_cmd(raw_cmd)
      v_proc, v_err = self.run_cmd_checked(
          wrapped_cmd,
          tool_name="openscad_build_and_render",
          cwd=eff_working_dir,
          env=gui_env,
          timeout_s=rem_view,
          stage=f"openscad_render_{view_name}",
      )
      if v_err is not None and v_err.get("cancelled"):
        return v_err
      if v_err is not None and (
          v_err.get("timed_out")
          or v_err.get("stall_detected")
          or v_err.get("status") == "timeout"
      ):
        break
      if (
          v_proc is not None
          and v_proc.returncode == 0
          and os.path.isfile(out_vpng)
          and os.path.getsize(out_vpng) > 0
      ):
        native_view_pngs[view_name] = out_vpng

    tris, stl_meta = parse_stl_triangles_and_metrology(stl_path)
    sheet_png = f"{stem}_multiview.png"
    rendered_sheet = (
        render_multiview_triangles_png(tris, sheet_png) if tris else ""
    )
    primary_png = native_view_pngs.get("iso") or rendered_sheet
    if output_png_path and primary_png and os.path.isfile(primary_png):
      resolved_out_png = _resolve_safe_output_path(
          output_png_path,
          default_name="scad_model.png",
          scratch_dir=self.scratch_dir,
          working_dir=eff_working_dir,
      )
      os.makedirs(
          os.path.dirname(os.path.abspath(resolved_out_png)), exist_ok=True
      )
      shutil.copyfile(primary_png, resolved_out_png)
      primary_png = resolved_out_png

    self.active_stl_path = stl_path
    self.jobs_completed += 1
    scad_result: dict[str, Any] = {
        "status": "ok",
        "kernel": "openscad",
        "scad_path": target_scad_path,
        "working_dir": eff_working_dir or self.scratch_dir,
        "stl_path": stl_path,
        "off_path": off_path if os.path.isfile(off_path) else "",
        "mesh_metrology": stl_meta,
        "metrology": {
            **stl_meta,
            "vertices": stl_meta.get("unique_vertex_count", 0),
            "faces": stl_meta.get("triangle_count", 0),
            "area_mm2": stl_meta.get("surface_area_mm2", 0),
        },
        "native_angle_pngs": native_view_pngs,
        "viewport_png": primary_png,
        "iso_viewport_png": native_view_pngs.get("iso", ""),
        "multiview_6angle_png": rendered_sheet,
    }
    if scad_warnings:
      scad_result["warnings"] = scad_warnings
    return scad_result

  def _gmsh_inp_has_3d_elements(self, inp_path: str) -> bool:
    """Returns True if `inp_path` contains at least one 3D continuum element."""
    if not os.path.isfile(inp_path):
      return False
    try:
      in_3d = False
      with open(inp_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
          line = raw_line.strip()
          if not line or line.startswith("**"):
            continue
          upper = line.upper()
          if upper.startswith("*ELEMENT"):
            m = re.search(r"TYPE\s*=\s*([A-Z0-9]+)", upper)
            in_3d = bool(m and m.group(1) in SUPPORTED_CONTINUUM_ELEMENTS)
            continue
          if upper.startswith("*"):
            in_3d = False
            continue
          if in_3d and "," in line:
            return True
    except OSError:
      return False
    return False

  def _run_custom_calculix_inp(
      self,
      *,
      custom_inp_path: str,
      custom_inp_content: str,
      study_type: str,
      poissons_ratio: float,
      total_force_n: float | None,
      yield_strength_mpa: float | None,
      timeout_s: float | None,
      progress_meta: dict[str, Any] | None = None,
  ) -> dict[str, Any]:
    """Solves a user-authored CalculiX `.inp` deck directly with `ccx`."""
    ccx_bin = _discover_ccx_binary()
    if not ccx_bin:
      return self._unavailable_response(
          "calculix_gmsh_run_fea",
          "calculix-ccx",
          "Missing native FEA binary: calculix-ccx.",
      )

    if custom_inp_path and custom_inp_content.strip():
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "input_validation",
          "error": (
              "Provide either `custom_inp_path` (or a `.inp` `step_file_path`)"
              " or `custom_inp_content`, not both."
          ),
      }

    job_id = f"ccx_custom_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    if custom_inp_content.strip():
      run_dir = tempfile.mkdtemp(prefix=f"{job_id}_", dir=self.scratch_dir)
      run_stem = job_id
      ccx_inp_path = os.path.join(run_dir, f"{run_stem}.inp")
      pathlib.Path(ccx_inp_path).write_text(
          custom_inp_content, encoding="utf-8"
      )
    else:
      resolved_inp = os.path.expanduser(custom_inp_path.strip())
      if resolved_inp and not os.path.isabs(resolved_inp):
        cand_in_scratch = os.path.join(self.scratch_dir, resolved_inp)
        if os.path.isfile(cand_in_scratch):
          resolved_inp = cand_in_scratch
        else:
          resolved_inp = os.path.abspath(resolved_inp)
      if not resolved_inp or not os.path.isfile(resolved_inp):
        return {
            "status": "error",
            "tool": "calculix_gmsh_run_fea",
            "stage": "input_validation",
            "error": f"CalculiX .inp file not found: {custom_inp_path!r}.",
        }
      if not resolved_inp.lower().endswith(".inp"):
        return {
            "status": "error",
            "tool": "calculix_gmsh_run_fea",
            "stage": "input_validation",
            "error": (
                "CalculiX `custom_inp_path` must end with `.inp` (got"
                f" {custom_inp_path!r}) so `ccx -i <stem>` can run in-place"
                " and preserve relative `*INCLUDE` paths."
            ),
        }
      run_dir = os.path.dirname(os.path.abspath(resolved_inp))
      run_stem = os.path.splitext(os.path.basename(resolved_inp))[0]
      ccx_inp_path = os.path.abspath(resolved_inp)

    ccx_frd_path = os.path.join(run_dir, f"{run_stem}.frd")
    ccx_dat_path = os.path.join(run_dir, f"{run_stem}.dat")
    ccx_sta_path = os.path.join(run_dir, f"{run_stem}.sta")
    for stale_path in (ccx_frd_path, ccx_dat_path, ccx_sta_path):
      try:
        os.unlink(stale_path)
      except FileNotFoundError:
        pass
      except OSError:
        pass
    if progress_meta is not None:
      progress_meta["phase"] = "inspecting_inp"
      progress_meta["sta_path"] = ccx_sta_path
      progress_meta["dat_path"] = ccx_dat_path
      progress_meta["frd_path"] = ccx_frd_path
      progress_meta["inp_path"] = ccx_inp_path
      progress_meta.pop("stdout_tail", None)
    deck_meta = summarize_custom_calculix_inp(ccx_inp_path)
    if progress_meta is not None:
      progress_meta["phase"] = "calculix_custom_inp_solve"

    solve_timeout_s = _resolve_tool_watchdog(timeout_s, DEFAULT_TOOL_WATCHDOG_S)
    if isinstance(progress_meta, Mapping):
      raw_dl = progress_meta.get("deadline_mono")
      if (
          isinstance(raw_dl, (int, float))
          and not isinstance(raw_dl, bool)
          and math.isfinite(float(raw_dl))
      ):
        rem_s = float(raw_dl) - _unbiased_working_clock_s()
        if rem_s <= 0.0:
          eff_budget_s = solve_timeout_s
          raw_to = progress_meta.get("timeout_s")
          if (
              isinstance(raw_to, (int, float))
              and not isinstance(raw_to, bool)
              and math.isfinite(float(raw_to))
          ):
            eff_budget_s = max(eff_budget_s, float(raw_to))
          return {
              "status": "error",
              "tool": "calculix_gmsh_run_fea",
              "timed_out": True,
              "error_code": "timeout",
              "stage": "calculix_custom_inp_solve",
              "timeout_s": round(eff_budget_s, 2),
              "error": (
                  "CalculiX custom `.inp` FEA budget"
                  f" ({eff_budget_s:.1f}s) exhausted before `ccx` launch."
              ),
              "remediation": (
                  "Increase `timeout_s` when calling `calculix_gmsh_run_fea`."
              ),
          }
        solve_timeout_s = rem_s

    ccx_env = _build_calculix_subprocess_env(ccx_bin)

    ccx_proc, timeout_err = self.run_cmd_checked(
        [ccx_bin, "-i", run_stem],
        tool_name="calculix_gmsh_run_fea",
        cwd=run_dir,
        env=ccx_env,
        timeout_s=solve_timeout_s,
        stage="calculix_custom_inp_solve",
        remediation=(
            "Check `.sta`/`.dat` convergence diagnostics or raise `timeout_s`"
            " for nonlinear contact / bolt-preload steps."
        ),
    )
    if timeout_err is not None:
      return _attach_solver_log_tail_on_timeout(
          timeout_err, (ccx_sta_path, ccx_dat_path)
      )
    if progress_meta is not None:
      progress_meta["phase"] = "postprocess"
    assert ccx_proc is not None
    has_nonempty_frd = (
        os.path.isfile(ccx_frd_path) and os.path.getsize(ccx_frd_path) > 0
    )
    has_nonempty_dat = (
        os.path.isfile(ccx_dat_path) and os.path.getsize(ccx_dat_path) > 0
    )
    sta_has_err, sta_err_line, sta_tail = _scan_ccx_log_for_errors(ccx_sta_path)
    dat_has_err, dat_err_line, dat_tail = _scan_ccx_log_for_errors(ccx_dat_path)
    stdout_err_m = _CCX_ERROR_LINE_RE.search(ccx_proc.stdout or "")
    stderr_err_m = _CCX_ERROR_LINE_RE.search(ccx_proc.stderr or "")
    has_ccx_error = bool(
        sta_has_err or dat_has_err or stdout_err_m or stderr_err_m
    )
    if (
        ccx_proc.returncode != 0
        or has_ccx_error
        or not (has_nonempty_frd or has_nonempty_dat)
    ):
      err_prefix = "CalculiX (`ccx`) custom `.inp` solver execution failed."
      if has_ccx_error and ccx_proc.returncode == 0:
        first_err = sta_err_line or dat_err_line
        err_prefix = (
            "CalculiX (`ccx`) reported `*ERROR` despite exit code 0"
            + (f" ({first_err})." if first_err else ".")
        )
      elif not (has_nonempty_frd or has_nonempty_dat):
        err_prefix = (
            "CalculiX (`ccx`) produced no non-empty `.frd` or `.dat` output."
        )
      dll_hint = _calculix_dll_not_found_remediation(ccx_proc.returncode)
      err_out: dict[str, Any] = {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "calculix_custom_inp_solve",
          "calculix_inp_path": ccx_inp_path,
          "exit_code": ccx_proc.returncode,
          "stdout": ccx_proc.stdout[-2000:],
          "stderr": ccx_proc.stderr[-2000:],
          "mesh_summary": {
              k: v
              for k, v in deck_meta.items()
              if k not in ("nodes_map", "boundary_node_tris")
          },
          "error": (
              format_subprocess_error_message(
                  err_prefix,
                  ccx_proc.stderr,
                  ccx_proc.stdout,
              )
              + dll_hint
          ),
      }
      if dll_hint:
        err_out["error_code"] = "calculix_dll_not_found"
      if sta_tail:
        err_out["sta_tail"] = sta_tail
      if dat_tail:
        err_out["dat_tail"] = dat_tail
      return err_out

    nodes_map = deck_meta.pop("nodes_map", {})
    boundary_node_tris = deck_meta.pop("boundary_node_tris", [])
    fea_results = parse_calculix_frd_and_dat(
        ccx_frd_path, ccx_dat_path, nodes_map, poissons_ratio=poissons_ratio
    )
    nodal_field = fea_results.pop("nodal_scalar_field", {})
    fea_results.pop("nodal_von_mises", None)
    fea_results.pop("nodal_disp_mag", None)
    fea_results.pop("nodal_disp_vectors", None)
    fea_results.pop("disp_steps", None)
    fea_results.pop("nodal_temperatures", None)
    frd_coords = fea_results.pop("frd_coords", {})

    contour_png = ""
    if boundary_node_tris and frd_coords:
      plot_tris = []
      plot_scalars = []
      for n0, n1, n2 in boundary_node_tris:
        if n0 in frd_coords and n1 in frd_coords and n2 in frd_coords:
          plot_tris.append((frd_coords[n0], frd_coords[n1], frd_coords[n2]))
          s_avg = (
              nodal_field.get(n0, 0.0)
              + nodal_field.get(n1, 0.0)
              + nodal_field.get(n2, 0.0)
          ) / 3.0
          plot_scalars.append(s_avg)
      if plot_tris:
        if not nodal_field:
          eff_scalar_label = ""
        elif "max_von_mises_mpa" in fea_results:
          eff_scalar_label = "MPA"
        elif "max_displacement_mm" in fea_results:
          eff_scalar_label = "mm"
        elif "max_temperature_c" in fea_results:
          eff_scalar_label = "C"
        else:
          eff_scalar_label = ""
        contour_png = render_multiview_triangles_png(
            plot_tris,
            os.path.join(self.scratch_dir, f"{job_id}_contour.png"),
            scalar_per_tri=plot_scalars if nodal_field else None,
            scalar_label=eff_scalar_label,
        )

    if (
        yield_strength_mpa is not None
        and float(yield_strength_mpa) > 0.0
        and isinstance(fea_results, dict)
    ):
      vm_val = fea_results.get("max_von_mises_mpa")
      if vm_val is None:
        vm_val = fea_results.get("von_mises_max_mpa")
      if isinstance(vm_val, (int, float)) and float(vm_val) > 0.0:
        fea_results["safety_factor"] = round(
            float(yield_strength_mpa) / float(vm_val), 3
        )

    with self._state_lock:
      self.jobs_completed += 1

    ccx_fea_trust: dict[str, Any] | None = None
    study_norm = study_type.strip().lower()
    step_kws = deck_meta.get("step_keywords") or []
    only_non_static_steps = bool(step_kws) and all(
        kw in _NON_STATIC_CCX_STEPS for kw in step_kws
    )
    if (
        _fea_trust is not None
        and not only_non_static_steps
        and study_norm not in (
            "thermal",
            "heat_transfer",
            "frequency",
            "modal",
            "buckle",
            "buckling",
        )
        and isinstance(fea_results, dict)
        and not (
            deck_meta.get("has_thermal_step")
            and "max_von_mises_mpa" not in fea_results
            and "max_displacement_mm" not in fea_results
        )
    ):
      ccx_dat_txt = ""
      if os.path.isfile(ccx_dat_path):
        try:
          ccx_dat_txt = pathlib.Path(ccx_dat_path).read_text(
              encoding="utf-8", errors="replace"
          )
        except OSError:
          ccx_dat_txt = ""
      ccx_fea_trust = _fea_trust.audit_calculix_result(
          fea_results,
          dat_text=ccx_dat_txt,
          applied_force_n=total_force_n,
          yield_strength_mpa=yield_strength_mpa,
      )

    out_custom: dict[str, Any] = {
        "status": "ok",
        "kernel": "calculix_ccx_custom_inp",
        "study_type": study_type or "custom",
        "calculix_inp_path": ccx_inp_path,
        "calculix_frd_path": (
            ccx_frd_path if os.path.isfile(ccx_frd_path) else ""
        ),
        "calculix_dat_path": (
            ccx_dat_path if os.path.isfile(ccx_dat_path) else ""
        ),
        "calculix_sta_path": (
            ccx_sta_path if os.path.isfile(ccx_sta_path) else ""
        ),
        "mesh_summary": deck_meta,
        "warnings": deck_meta.get("warnings", []),
        "results": fea_results,
        "cae_contour_png": contour_png,
        "viewport_png": contour_png,
    }
    if ccx_fea_trust is not None:
      out_custom["fea_trust"] = ccx_fea_trust
    return out_custom

  def calculix_gmsh_run_fea(
      self,
      step_file_path: str = "",
      study_type: str = "static",
      mesh_size_mm: float = 2.0,
      youngs_modulus_mpa: float = 68900.0,
      poissons_ratio: float = 0.33,
      density_kg_m3: float = 2700.0,
      fixed_bbox_face: str = "z_min",
      load_bbox_face: str = "z_max",
      total_force_n: float | None = None,
      delta_t_celsius: float = 0.0,
      load_dof: int = 0,
      heat_power_w: float | None = None,
      sink_temp_c: float = 25.0,
      thermal_conductivity_w_mk: float = 167.0,
      convection_h_w_m2k: float | None = None,
      ambient_temp_c: float | None = None,
      fixed_region_bbox: Sequence[float] | None = None,
      load_region_bbox: Sequence[float] | None = None,
      yield_strength_mpa: float | None = None,
      timeout_s: float | None = None,
      custom_inp_path: str = "",
      custom_inp_content: str = "",
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Meshes a `.STEP` solid with real Gmsh (`gmsh -3`) or solves a custom `.inp` deck in CalculiX (`ccx`).

    Prefer commercial FEA/CFD solvers (`sw_run_cosmos_fea`,
    `ansys_mechanical_or_fluent_run`, `abaqus_or_floefd_run`,
    `comsol_or_matlab_batch_run`, `em_tool_control`) whenever installed or
    licensed; use `calculix_gmsh_run_fea` when open-source FEA is requested or
    no commercial solver is available. Pass `custom_inp_path` (or a `.inp`
    `step_file_path`) or `custom_inp_content` to execute a user-authored
    CalculiX deck directly with `ccx` (supporting multi-material sections,
    `*CONTACT PAIR`, `*TIE`, `*PRE-TENSION SECTION`, multi-step `*STATIC`, and
    `*INCLUDE` without requiring `gmsh`). Long solves exceeding `sync_wait_s`
    hand off to non-error `status="in_progress"` with `job_id`, live `.sta`
    convergence progress (`calculix_progress`), live `timeout_s` extension on
    poll, and `cancel_job_id` cancellation.

    Args:
      step_file_path: Path to `.STEP` file (or `.inp` deck for direct `ccx`
        passthrough; if empty and no custom `.inp` is provided, uses
        `active_step_path`).
      study_type: `'static'`, `'frequency'` (`'modal'`), `'buckle'`
        (`'buckling'`), `'thermal'` (`'heat_transfer'`), or `'custom'`.
      mesh_size_mm: Target Gmsh 3D tetrahedral element edge length in `mm`.
      youngs_modulus_mpa: Isotropic Young's modulus in `MPa` (default 68900 Al
        6061).
      poissons_ratio: Poisson's ratio (default 0.33).
      density_kg_m3: Density in `kg/m^3` (converted to `tonne/mm^3` for `ccx`).
      fixed_bbox_face: Bounding box face restrained (`x_min`, `x_max`, `y_min`,
        `y_max`, `z_min`, `z_max`, or `'none'` for free-free modal).
      load_bbox_face: Bounding box face where `total_force_n` or thermal BC
        acts.
      total_force_n: Applied total force in `N` (defaults to `500.0` for
        auto-meshed structural studies ONLY; never silently injected for thermal
        or custom `.inp` studies).
      delta_t_celsius: Temperature rise `C` relative to `sink_temp_c`.
      load_dof: Optional explicit force DOF (`1..3`), or `0` for face normal.
      heat_power_w: Explicit total heat load in `W` for steady-state thermal.
      sink_temp_c: Dirichlet sink / reference temperature in `C` (default 25.0).
      thermal_conductivity_w_mk: Thermal conductivity in `W/(m*K)` (default
        167).
      convection_h_w_m2k: Optional convective film coefficient `h` in
        `W/(m^2*K)` emitted as CalculiX `*FILM` on exterior non-Dirichlet faces.
      ambient_temp_c: Optional ambient temperature in `C` for `*FILM` convection
        (defaults to `sink_temp_c`).
      fixed_region_bbox: Optional 6-float ROI `[min_x, min_y, min_z, max_x,
        max_y, max_z]` (mm) to restrain interior faces/holes.
      load_region_bbox: Optional 6-float ROI `[min_x, min_y, min_z, max_x,
        max_y, max_z]` (mm) to load interior faces.
      yield_strength_mpa: Optional material yield strength in MPa for safety
        factor computation.
      timeout_s: Optional execution timeout in seconds (or live deadline
        extension when polling `job_id`).
      custom_inp_path: Optional path to a user-authored CalculiX `.inp` deck to
        solve directly with `ccx` (preserving relative `*INCLUDE` paths).
      custom_inp_content: Optional raw CalculiX `.inp` deck text to write and
        solve directly with `ccx`.
      job_id: Optional async job identifier returned by a prior `in_progress`
        handoff to poll live `.sta`/solver progress or collect final results.
      cancel_job_id: Optional async job identifier to cancel and reap its
        CalculiX/Gmsh process group cleanly.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running FEA solve off to non-error `in_progress` + `job_id`
        polling (capped at `60s`; defaults to `45s` via
        `GEMCAD_CALCULIX_SYNC_WAIT_S` when `timeout_s` is larger).

    Returns:
      Dictionary with mesh/deck summary, CalculiX peak von Mises stress
      (`MPa`), peak displacement (`mm`), natural frequencies (`Hz`), buckling
      factors, or temperatures (`C`), `fea_trust`, and `cae_contour_png`, or
      non-error `in_progress` with `job_id` and `calculix_progress` when
      execution exceeds `sync_wait_s`.
    """
    if str(cancel_job_id or "").strip():
      return self._cancel_cadquery_async_job(
          cancel_job_id, tool_name="calculix_gmsh_run_fea"
      )
    if str(job_id or "").strip():
      return self._poll_cadquery_async_job(
          job_id,
          tool_name="calculix_gmsh_run_fea",
          wait_s=sync_wait_s,
          timeout_s=timeout_s,
      )
    is_custom_inp = bool(
        custom_inp_path.strip()
        or custom_inp_content.strip()
        or step_file_path.strip().lower().endswith(".inp")
    )
    eff_timeout_s = _resolve_tool_watchdog(
        timeout_s, DEFAULT_TOOL_WATCHDOG_S if is_custom_inp else 840.0
    )
    eff_sync_wait_s = _resolve_cadquery_sync_wait_s(
        sync_wait_s,
        eff_timeout_s=eff_timeout_s,
        env_var="GEMCAD_CALCULIX_SYNC_WAIT_S",
    )
    impl_kwargs: dict[str, Any] = dict(
        step_file_path=step_file_path,
        study_type=study_type,
        mesh_size_mm=mesh_size_mm,
        youngs_modulus_mpa=youngs_modulus_mpa,
        poissons_ratio=poissons_ratio,
        density_kg_m3=density_kg_m3,
        fixed_bbox_face=fixed_bbox_face,
        load_bbox_face=load_bbox_face,
        total_force_n=total_force_n,
        delta_t_celsius=delta_t_celsius,
        load_dof=load_dof,
        heat_power_w=heat_power_w,
        sink_temp_c=sink_temp_c,
        thermal_conductivity_w_mk=thermal_conductivity_w_mk,
        convection_h_w_m2k=convection_h_w_m2k,
        ambient_temp_c=ambient_temp_c,
        fixed_region_bbox=fixed_region_bbox,
        load_region_bbox=load_region_bbox,
        yield_strength_mpa=yield_strength_mpa,
        timeout_s=timeout_s,
        custom_inp_path=custom_inp_path,
        custom_inp_content=custom_inp_content,
    )
    if eff_sync_wait_s is None:
      return self._calculix_gmsh_run_fea_impl(**impl_kwargs)
    return self._run_async_cad_tool(
        impl_fn=self._calculix_gmsh_run_fea_impl,
        impl_kwargs=impl_kwargs,
        tool_name="calculix_gmsh_run_fea",
        job_prefix="ccx_",
        thread_name_prefix="gemcad-ccx-async-",
        initial_engine="calculix",
        sync_wait_s=eff_sync_wait_s,
        timeout_s=eff_timeout_s,
        include_run_start_ts=True,
    )

  def _calculix_gmsh_run_fea_impl(
      self,
      step_file_path: str = "",
      study_type: str = "static",
      mesh_size_mm: float = 2.0,
      youngs_modulus_mpa: float = 68900.0,
      poissons_ratio: float = 0.33,
      density_kg_m3: float = 2700.0,
      fixed_bbox_face: str = "z_min",
      load_bbox_face: str = "z_max",
      total_force_n: float | None = None,
      delta_t_celsius: float = 0.0,
      load_dof: int = 0,
      heat_power_w: float | None = None,
      sink_temp_c: float = 25.0,
      thermal_conductivity_w_mk: float = 167.0,
      convection_h_w_m2k: float | None = None,
      ambient_temp_c: float | None = None,
      fixed_region_bbox: Sequence[float] | None = None,
      load_region_bbox: Sequence[float] | None = None,
      yield_strength_mpa: float | None = None,
      timeout_s: float | None = None,
      custom_inp_path: str = "",
      custom_inp_content: str = "",
      precomputed_call_uid: str = "",
      progress_meta: dict[str, Any] | None = None,
  ) -> dict[str, Any]:
    """Internal implementation of Gmsh + CalculiX FEA execution."""
    del precomputed_call_uid
    eff_custom_inp_path = custom_inp_path.strip()
    if not eff_custom_inp_path and step_file_path.strip().lower().endswith(
        ".inp"
    ):
      eff_custom_inp_path = step_file_path.strip()
    if eff_custom_inp_path or custom_inp_content.strip():
      return self._run_custom_calculix_inp(
          custom_inp_path=eff_custom_inp_path,
          custom_inp_content=custom_inp_content,
          study_type=study_type,
          poissons_ratio=poissons_ratio,
          total_force_n=total_force_n,
          yield_strength_mpa=yield_strength_mpa,
          timeout_s=timeout_s,
          progress_meta=progress_meta,
      )

    study_norm_pre = study_type.strip().lower()
    if study_norm_pre == "custom":
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "input_validation",
          "error": (
              "`study_type='custom'` requires `custom_inp_path`,"
              " `custom_inp_content`, or a `.inp` `step_file_path`."
          ),
      }
    if (
        study_norm_pre in ("thermal", "heat_transfer")
        and heat_power_w is None
        and total_force_n is None
        and abs(delta_t_celsius) <= 1e-9
    ):
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "input_validation",
          "error": (
              "Thermal study requires an explicit thermal load: pass "
              "`heat_power_w` (Watts) or a non-zero `delta_t_celsius` (or an "
              "explicit legacy `total_force_n` in Watts). Refusing to silently "
              "inject the 500.0 N structural default as 500.0 W."
          ),
      }
    gmsh_bin = _discover_gmsh_binary()
    ccx_bin = _discover_ccx_binary()
    if not gmsh_bin or not ccx_bin:
      missing = [
          name
          for name, ok in (
              ("gmsh", bool(gmsh_bin)),
              ("calculix-ccx", bool(ccx_bin)),
          )
          if not ok
      ]
      return self._unavailable_response(
          "calculix_gmsh_run_fea",
          "+".join(missing),
          f"Missing native FEA binary/binaries: {', '.join(missing)}.",
      )

    resolved_step = step_file_path.strip() or self.active_step_path
    if resolved_step and not os.path.isabs(resolved_step):
      cand_in_scratch = os.path.join(self.scratch_dir, resolved_step)
      if os.path.isfile(cand_in_scratch):
        resolved_step = cand_in_scratch
    if not resolved_step or not os.path.isfile(resolved_step):
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "error": f"STEP file not found: {step_file_path!r}.",
      }
    resolved_step = os.path.realpath(resolved_step)
    try:
      _validate_gmsh_geo_merge_path(resolved_step)
    except ValueError as exc:
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "gmsh_meshing",
          "error": str(exc),
      }

    study_slug = (
        _SAFE_SESSION_ID_RE.sub("_", study_type.strip().lower()).strip("_")
        or "static"
    )
    job_id = f"ccx_{study_slug}_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    fea_work_dir = tempfile.mkdtemp(prefix=f"{job_id}_", dir=self.scratch_dir)
    geo_path = os.path.join(fea_work_dir, f"{job_id}.geo")
    gmsh_inp_path = os.path.join(fea_work_dir, f"{job_id}_gmsh_raw.inp")
    ccx_inp_path = os.path.join(fea_work_dir, f"{job_id}.inp")
    ccx_frd_path = os.path.join(fea_work_dir, f"{job_id}.frd")
    ccx_dat_path = os.path.join(fea_work_dir, f"{job_id}.dat")
    ccx_sta_path = os.path.join(fea_work_dir, f"{job_id}.sta")

    eff_h = max(0.15, float(mesh_size_mm))

    def _build_occ_geo(
        step_for_geo: str,
        h_max: float,
        alg_3d: int = 1,
        sew_faces: int = 0,
        second_order_linear: int = 0,
    ) -> str:
      escaped_in = _validate_gmsh_geo_merge_path(os.path.realpath(step_for_geo))
      sew_block = ""
      if sew_faces:
        sew_block = (
            "Geometry.OCCFixDegenerated = 1;\n"
            "Geometry.OCCFixSmallEdges = 1;\n"
            "Geometry.OCCFixSmallFaces = 1;\n"
            "Geometry.OCCSewFaces = 1;\n"
        )
      return (
          'SetFactory("OpenCASCADE");\n'
          + sew_block
          + f'Merge "{escaped_in}";\n'
          "Coherence;\n"
          "v() = Volume{:};\n"
          "If (#v() == 0)\n"
          "  s() = Surface{:};\n"
          "  If (#s() > 0)\n"
          "    sl = newsl; Surface Loop(sl) = {s()};\n"
          "    nv = newv; Volume(nv) = {sl};\n"
          "    v() = Volume{:};\n"
          "  EndIf\n"
          "EndIf\n"
          "If (#v() > 1)\n"
          "  BooleanFragments{ Volume{v()}; Delete; }{}\n"
          "  v() = Volume{:};\n"
          "EndIf\n"
          "If (#v() > 0)\n"
          '  Physical Volume("EallVol") = {v()};\n'
          "EndIf\n"
          "Mesh.SaveAll = 1;\n"
          f"Mesh.CharacteristicLengthMin = {h_max * 0.20:.6f};\n"
          f"Mesh.CharacteristicLengthMax = {h_max:.6f};\n"
          f"Mesh.Algorithm3D = {alg_3d};\n"
          f"Mesh.SecondOrderLinear = {int(second_order_linear)};\n"
      )

    fea_total_budget_s = _resolve_tool_watchdog(timeout_s, 840.0)
    fea_deadline = _unbiased_working_clock_s() + fea_total_budget_s
    caller_explicit_fea_timeout = (
        _normalize_optional_timeout(timeout_s) is not None
    )

    def _remaining_fea_budget(cap_s: float | None = None) -> float:
      eff_dl = fea_deadline
      if isinstance(progress_meta, Mapping):
        raw_dl = progress_meta.get("deadline_mono")
        if isinstance(raw_dl, (int, float)) and math.isfinite(float(raw_dl)):
          eff_dl = max(eff_dl, float(raw_dl))
      rem = max(0.0, eff_dl - _unbiased_working_clock_s())
      return min(rem, cap_s) if cap_s is not None else rem

    if progress_meta is not None:
      progress_meta["phase"] = "gmsh_meshing"
      progress_meta["sta_path"] = ccx_sta_path
      progress_meta["dat_path"] = ccx_dat_path
      progress_meta["frd_path"] = ccx_frd_path
      progress_meta["inp_path"] = ccx_inp_path

    def _fea_budget_exhausted_error(stage_name: str) -> dict[str, Any]:
      eff_budget_s = fea_total_budget_s
      if isinstance(progress_meta, Mapping):
        raw_to = progress_meta.get("timeout_s")
        if (
            isinstance(raw_to, (int, float))
            and not isinstance(raw_to, bool)
            and math.isfinite(float(raw_to))
        ):
          eff_budget_s = max(eff_budget_s, float(raw_to))
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "timed_out": True,
          "error_code": "timeout",
          "stage": stage_name,
          "timeout_s": round(eff_budget_s, 2),
          "error": (
              "CalculiX/Gmsh FEA total budget"
              f" ({eff_budget_s:.1f}s) exhausted before `{stage_name}`."
          ),
          "remediation": (
              "Increase `mesh_size_mm` to coarsen the tetrahedral mesh or pass"
              " a larger `timeout_s`."
          ),
      }

    def _try_sew_open_step_via_ocp(src_step: str, dst_step: str) -> bool:
      """Optional permissive OCP-only shell sewing fallback (never imports gmsh)."""
      rem_sew = _remaining_fea_budget(60.0)
      if rem_sew < 10.0:
        return False
      ocp_py = self._find_python_with_module("OCP")
      if not ocp_py:
        return False
      sew_drv = os.path.join(fea_work_dir, f"_{job_id}_ocp_sew.py")
      sew_code = textwrap.dedent(f"""\
          import os
          from OCP.BRep import BRep_Builder
          from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeSolid, BRepBuilderAPI_Sewing
          from OCP.STEPControl import STEPControl_AsIs, STEPControl_Reader, STEPControl_Writer
          from OCP.TopAbs import TopAbs_SHELL
          from OCP.TopExp import TopExp_Explorer
          from OCP.TopoDS import TopoDS, TopoDS_Compound

          rdr = STEPControl_Reader()
          if int(rdr.ReadFile({src_step!r})) != 1:
            raise SystemExit(1)
          rdr.TransferRoots()
          shp = rdr.OneShape()
          sew = BRepBuilderAPI_Sewing(1e-2)
          sew.Add(shp)
          sew.Perform()
          sewn = sew.SewedShape()
          comp = TopoDS_Compound()
          bb = BRep_Builder()
          bb.MakeCompound(comp)
          added = 0
          exp = TopExp_Explorer(sewn, TopAbs_SHELL)
          while exp.More():
            sh = TopoDS.Shell_s(exp.Current())
            ms = BRepBuilderAPI_MakeSolid(sh)
            if ms.IsDone():
              bb.Add(comp, ms.Solid())
              added += 1
            exp.Next()
          if added == 0:
            raise SystemExit(1)
          wrt = STEPControl_Writer()
          wrt.Transfer(comp, STEPControl_AsIs)
          ok = int(wrt.Write({dst_step!r})) == 1 and os.path.isfile({dst_step!r})
          raise SystemExit(0 if ok else 1)
          """)
      pathlib.Path(sew_drv).write_text(sew_code, encoding="utf-8")
      sew_proc, sew_to = self.run_cmd_checked(
          [ocp_py, sew_drv],
          tool_name="calculix_gmsh_run_fea",
          timeout_s=rem_sew,
          stage="ocp_step_sew_fallback",
      )
      return (
          sew_to is None
          and sew_proc is not None
          and sew_proc.returncode == 0
          and os.path.isfile(dst_step)
      )

    # Invoke Gmsh strictly as an isolated OS CLI subprocess (`gmsh -3 ...`),
    # never importing GPL Python bindings in-process.
    gmsh_proc: subprocess.CompletedProcess[str] | None = None
    active_step = resolved_step
    cli_passes: tuple[tuple[float, str, int, int, int], ...] = (
        (eff_h, "2", 1, 0, 0),
        (eff_h, "2", 1, 1, 1),
        (eff_h, "1", 1, 1, 0),
        (max(0.1, eff_h * 0.5), "1", 10, 1, 0),
    )
    pass1_cap_s = (
        fea_total_budget_s
        if caller_explicit_fea_timeout
        else min(420.0, fea_total_budget_s * 0.55)
    )
    for pass_idx, (h_try, order_str, alg_id, sew_flag, sec_lin) in enumerate(
        cli_passes
    ):
      rem_mesh = _remaining_fea_budget(pass1_cap_s if pass_idx == 0 else None)
      if pass_idx > 0 and rem_mesh < 15.0:
        break
      # Skip Pass 4's 0.5x mesh refinement (~8x tet blowup) if budget is tight.
      if pass_idx == 3 and rem_mesh < max(60.0, fea_total_budget_s * 0.35):
        break
      sew_attempted = False
      if pass_idx == 2 and not self._gmsh_inp_has_3d_elements(gmsh_inp_path):
        sew_attempted = True
        sewn_cand = os.path.join(fea_work_dir, f"{job_id}_sewn.step")
        if _try_sew_open_step_via_ocp(resolved_step, sewn_cand):
          active_step = sewn_cand
      rem_after_sew = _remaining_fea_budget(
          pass1_cap_s if pass_idx == 0 else None
      )
      if (pass_idx > 0 or sew_attempted) and rem_after_sew < 5.0:
        return _fea_budget_exhausted_error(f"gmsh_meshing_pass{pass_idx + 1}")
      if pass_idx == 0 and rem_after_sew <= 0.05:
        return _fea_budget_exhausted_error("gmsh_meshing_pass1")
      pathlib.Path(geo_path).write_text(
          _build_occ_geo(
              active_step,
              h_try,
              alg_id,
              sew_faces=sew_flag,
              second_order_linear=sec_lin,
          ),
          encoding="utf-8",
      )
      gmsh_proc, timeout_err_cli = self.run_cmd_checked(
          [
              gmsh_bin,
              geo_path,
              "-3",
              "-order",
              order_str,
              "-format",
              "inp",
              "-o",
              gmsh_inp_path,
          ],
          tool_name="calculix_gmsh_run_fea",
          timeout_s=rem_after_sew,
          stage=f"gmsh_meshing_pass{pass_idx + 1}",
          remediation="Increase mesh_size_mm to coarsen the tetrahedral mesh.",
      )
      if timeout_err_cli is not None:
        return timeout_err_cli
      if (
          gmsh_proc is not None
          and gmsh_proc.returncode == 0
          and self._gmsh_inp_has_3d_elements(gmsh_inp_path)
      ):
        break

    if (
        gmsh_proc is None
        or gmsh_proc.returncode != 0
        or not os.path.isfile(gmsh_inp_path)
    ):
      err_out = gmsh_proc.stdout if gmsh_proc is not None else ""
      err_err = gmsh_proc.stderr if gmsh_proc is not None else ""
      return {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "gmsh_meshing",
          "exit_code": gmsh_proc.returncode if gmsh_proc is not None else -1,
          "stdout": err_out[-2000:],
          "stderr": err_err[-2000:],
          "error": format_subprocess_error_message(
              "Gmsh 3D tetrahedral meshing failed on STEP solid.",
              err_err,
              err_out,
          ),
      }

    ccx_env = _build_calculix_subprocess_env(ccx_bin)

    def _build_deck_and_solve(
        solve_stage: str,
        *,
        remediation: str = "",
    ) -> tuple[
        dict[str, Any] | None,
        subprocess.CompletedProcess[str] | None,
        dict[str, Any] | None,
    ]:
      if progress_meta is not None:
        progress_meta["phase"] = "inp_generation"
      try:
        built_deck = build_calculix_deck_from_gmsh_inp(
            gmsh_inp_path,
            ccx_inp_path,
            study_type=study_type,
            youngs_modulus_mpa=youngs_modulus_mpa,
            poissons_ratio=poissons_ratio,
            density_kg_m3=density_kg_m3,
            fixed_bbox_face=fixed_bbox_face,
            load_bbox_face=load_bbox_face,
            total_force_n=total_force_n,
            delta_t_celsius=delta_t_celsius,
            load_dof=load_dof,
            heat_power_w=heat_power_w,
            sink_temp_c=sink_temp_c,
            thermal_conductivity_w_mk=thermal_conductivity_w_mk,
            convection_h_w_m2k=convection_h_w_m2k,
            ambient_temp_c=ambient_temp_c,
            fixed_region_bbox=fixed_region_bbox,
            load_region_bbox=load_region_bbox,
        )
      except (RuntimeError, ValueError) as err:
        return (
            None,
            None,
            {
                "status": "error",
                "tool": "calculix_gmsh_run_fea",
                "stage": "inp_generation",
                "error": str(err),
            },
        )
      rem_solve = _remaining_fea_budget()
      if rem_solve < 5.0:
        return None, None, _fea_budget_exhausted_error(solve_stage)
      if progress_meta is not None:
        progress_meta["phase"] = solve_stage
        progress_meta.pop("stdout_tail", None)
      proc, timeout_err = self.run_cmd_checked(
          [ccx_bin, "-i", job_id],
          tool_name="calculix_gmsh_run_fea",
          cwd=fea_work_dir,
          env=ccx_env,
          timeout_s=rem_solve,
          stage=solve_stage,
          remediation=remediation,
      )
      if timeout_err is not None:
        return (
            None,
            None,
            _attach_solver_log_tail_on_timeout(
                timeout_err, (ccx_sta_path, ccx_dat_path)
            ),
        )
      if progress_meta is not None:
        progress_meta["phase"] = "postprocess"
      assert proc is not None
      return built_deck, proc, None

    deck_meta, ccx_proc, solve_err = _build_deck_and_solve(
        "calculix_solve",
        remediation="Increase mesh_size_mm to reduce DOFs and solve time.",
    )
    if solve_err is not None:
      return solve_err
    assert deck_meta is not None and ccx_proc is not None
    if (
        ccx_proc.returncode != 0
        and gmsh_bin
        and "nonpositive jacobian" in (
            ccx_proc.stdout + ccx_proc.stderr
        ).lower()
    ):
      for fb_order, fb_sec_lin, fb_stage in (
          ("2", 1, "order2_linear"),
          ("1", 0, "order1"),
      ):
        rem_fb_mesh = _remaining_fea_budget()
        if rem_fb_mesh < 15.0:
          break
        pathlib.Path(geo_path).write_text(
            _build_occ_geo(
                active_step, eff_h, 1, second_order_linear=fb_sec_lin
            ),
            encoding="utf-8",
        )
        gmsh_fallback, fb_gmsh_timeout = self.run_cmd_checked(
            [
                gmsh_bin,
                geo_path,
                "-3",
                "-order",
                fb_order,
                "-format",
                "inp",
                "-o",
                gmsh_inp_path,
            ],
            tool_name="calculix_gmsh_run_fea",
            timeout_s=rem_fb_mesh,
            stage=f"gmsh_meshing_{fb_stage}_fallback",
        )
        if fb_gmsh_timeout is not None:
          return fb_gmsh_timeout
        assert gmsh_fallback is not None
        if gmsh_fallback.returncode == 0 and self._gmsh_inp_has_3d_elements(
            gmsh_inp_path
        ):
          fb_deck, fb_proc, fb_err = _build_deck_and_solve(
              f"calculix_solve_{fb_stage}_fallback"
          )
          if fb_err is not None:
            return fb_err
          assert fb_deck is not None and fb_proc is not None
          deck_meta, ccx_proc = fb_deck, fb_proc
          if ccx_proc.returncode == 0 or (
              "nonpositive jacobian" not in (
                  ccx_proc.stdout + ccx_proc.stderr
              ).lower()
          ):
            break
    if ccx_proc.returncode != 0 or not (
        os.path.isfile(ccx_frd_path) or os.path.isfile(ccx_dat_path)
    ):
      err_hint = ""
      if deck_meta.get("skipped_gapped_thermal_interfaces"):
        err_hint = (
            " Disconnected solid(s) separated by an air gap (> 0.05 mm) were "
            "intentionally NOT thermally shorted via *EQUATION; add "
            "`convection_h_w_m2k` (*FILM) or close the CAD contact gap."
        )
      dll_hint = _calculix_dll_not_found_remediation(ccx_proc.returncode)
      err_hint += dll_hint
      solve_fail_out: dict[str, Any] = {
          "status": "error",
          "tool": "calculix_gmsh_run_fea",
          "stage": "calculix_solve",
          "exit_code": ccx_proc.returncode,
          "stdout": ccx_proc.stdout[-2000:],
          "stderr": ccx_proc.stderr[-2000:],
          "warnings": deck_meta.get("warnings", []),
          "skipped_gapped_thermal_interfaces": deck_meta.get(
              "skipped_gapped_thermal_interfaces", []
          ),
          "error": (
              format_subprocess_error_message(
                  "CalculiX (`ccx`) solver execution failed.",
                  ccx_proc.stderr,
                  ccx_proc.stdout,
              )
              + err_hint
          ),
      }
      if dll_hint:
        solve_fail_out["error_code"] = "calculix_dll_not_found"
      return solve_fail_out

    nodes_map = deck_meta.pop("nodes_map", {})
    boundary_node_tris = deck_meta.pop("boundary_node_tris", [])
    fea_results = parse_calculix_frd_and_dat(
        ccx_frd_path, ccx_dat_path, nodes_map, poissons_ratio=poissons_ratio
    )
    nodal_field = fea_results.pop("nodal_scalar_field", {})
    fea_results.pop("nodal_von_mises", None)
    fea_results.pop("nodal_disp_mag", None)
    fea_results.pop("nodal_disp_vectors", None)
    fea_results.pop("disp_steps", None)
    fea_results.pop("nodal_temperatures", None)
    frd_coords = fea_results.pop("frd_coords", {})

    contour_png = ""
    if boundary_node_tris and frd_coords:
      plot_tris = []
      plot_scalars = []
      for n0, n1, n2 in boundary_node_tris:
        if n0 in frd_coords and n1 in frd_coords and n2 in frd_coords:
          plot_tris.append((frd_coords[n0], frd_coords[n1], frd_coords[n2]))
          s_avg = (
              nodal_field.get(n0, 0.0)
              + nodal_field.get(n1, 0.0)
              + nodal_field.get(n2, 0.0)
          ) / 3.0
          plot_scalars.append(s_avg)
      if plot_tris:
        eff_scalar_label = (
            "C"
            if study_norm_pre in ("thermal", "heat_transfer")
            else ("MPA" if nodal_field else "")
        )
        contour_png = render_multiview_triangles_png(
            plot_tris,
            os.path.join(fea_work_dir, f"{job_id}_contour.png"),
            scalar_per_tri=plot_scalars if nodal_field else None,
            scalar_label=eff_scalar_label,
        )

    if (
        yield_strength_mpa is not None
        and float(yield_strength_mpa) > 0.0
        and isinstance(fea_results, dict)
    ):
      vm_val = fea_results.get("max_von_mises_mpa")
      if vm_val is None:
        vm_val = fea_results.get("von_mises_max_mpa")
      if isinstance(vm_val, (int, float)) and float(vm_val) > 0.0:
        fea_results["safety_factor"] = round(
            float(yield_strength_mpa) / float(vm_val), 3
        )

    with self._state_lock:
      self.jobs_completed += 1
    non_static_ccx_studies = (
        "thermal",
        "heat_transfer",
        "frequency",
        "modal",
        "buckle",
        "buckling",
    )
    eff_reported_force = (
        500.0
        if (
            total_force_n is None
            and study_norm_pre not in non_static_ccx_studies
        )
        else total_force_n
    )
    ccx_fea_trust: dict[str, Any] | None = None
    if (
        _fea_trust is not None
        and study_norm_pre not in non_static_ccx_studies
        and isinstance(fea_results, dict)
    ):
      ccx_dat_txt = ""
      if os.path.isfile(ccx_dat_path):
        try:
          ccx_dat_txt = pathlib.Path(ccx_dat_path).read_text(
              encoding="utf-8", errors="replace"
          )
        except OSError:
          ccx_dat_txt = ""
      ccx_fea_trust = _fea_trust.audit_calculix_result(
          fea_results,
          dat_text=ccx_dat_txt,
          applied_force_n=eff_reported_force,
          yield_strength_mpa=yield_strength_mpa,
      )
    out_ccx: dict[str, Any] = {
        "status": "ok",
        "kernel": "gmsh_calculix_ccx",
        "study_type": study_type,
        "step_file_path": resolved_step,
        "calculix_inp_path": ccx_inp_path,
        "calculix_frd_path": (
            ccx_frd_path if os.path.isfile(ccx_frd_path) else ""
        ),
        "calculix_dat_path": (
            ccx_dat_path if os.path.isfile(ccx_dat_path) else ""
        ),
        "mesh_summary": deck_meta,
        "warnings": deck_meta.get("warnings", []),
        "skipped_gapped_thermal_interfaces": deck_meta.get(
            "skipped_gapped_thermal_interfaces", []
        ),
        "material_and_bc": {
            "youngs_modulus_mpa": youngs_modulus_mpa,
            "poissons_ratio": poissons_ratio,
            "density_kg_m3": density_kg_m3,
            "yield_strength_mpa": yield_strength_mpa,
            "fixed_bbox_face": fixed_bbox_face,
            "load_bbox_face": load_bbox_face,
            "fixed_region_bbox": (
                list(fixed_region_bbox) if fixed_region_bbox else None
            ),
            "load_region_bbox": (
                list(load_region_bbox) if load_region_bbox else None
            ),
            "load_dof": load_dof,
            "total_force_n": eff_reported_force,
            "delta_t_celsius": delta_t_celsius,
            "heat_power_w": heat_power_w,
            "sink_temp_c": sink_temp_c,
            "thermal_conductivity_w_mk": thermal_conductivity_w_mk,
            "convection_h_w_m2k": convection_h_w_m2k,
            "ambient_temp_c": ambient_temp_c,
        },
        "results": fea_results,
        "cae_contour_png": contour_png,
        "viewport_png": contour_png,
    }
    if ccx_fea_trust is not None:
      out_ccx["fea_trust"] = ccx_fea_trust
    return out_ccx

  def kicad_pcb_and_drc(
      self,
      action: str = "inspect",
      pcb_file_path: str = "",
      python_or_sexpr: str = "",
      python_code: str = "",
      script_path: str = "",
      working_dir: str = "",
      sch_file_path: str = "",
      refill_zones: bool = True,
      schematic_parity: bool | None = None,
      write_project_file: bool = False,
      export_step: bool | None = None,
      kicad_pcb_path: str = "",
      pcb_path: str = "",
      create_sample_if_missing: bool = False,
      board_width_mm: float = 68.0,
      board_height_mm: float = 44.0,
      export_step_path: str = "",
      export_gerber_dir: str = "",
      render_png_path: str = "",
      timeout_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Drives KiCad (`kicad-cli` + `kiutils`/`kipy`/`pcbnew`) for PCB editing, DRC, ERC, STEP & Gerber export.

    Scope & limitations: edits `.kicad_pcb` boards (via S-expression, `kiutils`,
    `kipy` IPC, or legacy `pcbnew`), runs `kicad-cli pcb drc` and
    `kicad-cli sch erc`, and exports `.STEP`/Gerbers/3D renders. Does NOT
    provide full interactive schematic capture or schematic authoring.

    Args:
      action: `'inspect'`, `'create_or_edit'`, `'drc'` (`'run_drc'`), `'erc'`
        (`'run_erc'`), `'render_and_export'`, or `'export_manufacturing'`.
      pcb_file_path: Target `.kicad_pcb` path (defaults to `board.kicad_pcb` in
        session `scratch_dir` or `active_pcb_path`).
      python_or_sexpr: Either a `(kicad_pcb ...)` S-expression string or a
        `kiutils`/`kipy`/`pcbnew` Python script when `action ==
        'create_or_edit'`.
      python_code: Alias for `python_or_sexpr`.
      script_path: Optional path to a workspace `.py` (or `.kicad_pcb`) script
        file for `action == 'create_or_edit'` (alternative to inline
        `python_or_sexpr`; defaults `working_dir` to the script's parent
        directory and adds it to `sys.path`).
      working_dir: Optional working directory for KiCad subprocess execution and
        relative import/file resolution.
      sch_file_path: Optional `.kicad_sch` schematic path for `action == 'erc'`
        (defaults to the sibling `<stem>.kicad_sch` of `pcb_file_path`).
      refill_zones: When True (default), passes `--refill-zones` to `kicad-cli
        pcb drc` (automatically guarded for older KiCad CLIs).
      schematic_parity: Controls `--schematic-parity` during `kicad-cli pcb drc`
        (`None` auto-enables when a sibling `.kicad_sch` exists; `True` forces;
        `False` disables; guarded for older KiCad CLIs).
      write_project_file: When True, writes/updates the sibling `.kicad_pro`
        with default footprint-mismatch rule overrides. Defaults to `False` so
        existing `.kicad_pro` and `.kicad_dru` project files are never silently
        overwritten.
      export_step: Whether to export a 3D ISO-10303 `.STEP` assembly of the PCB
        for MCAD enclosure interference checks.
      timeout_s: Optional per-stage execution timeout in seconds (defaults to
        `600.0s`, clamped to `30.0..1800.0s`).

    Returns:
      Dictionary with PCB metadata, JSON DRC (or ERC) violation counts, exported
      `.STEP` and Gerber paths, and raytraced 3D `.PNG` render (`viewport_png`).
    """
    eff_timeout_s = _resolve_kicad_stage_timeout(timeout_s)
    if not python_or_sexpr.strip():
      alias_code = python_code or str(kwargs.get("python_code") or "")
      if alias_code.strip():
        python_or_sexpr = alias_code

    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=python_or_sexpr,
        file_path=script_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="kicad_pcb_and_drc",
        inline_param_name="python_or_sexpr",
        file_param_name="script_path",
        allow_empty=True,
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    python_or_sexpr = resolved_in.text
    resolved_script_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir
    py_path_entries = _build_pythonpath_entries(
        script_path=resolved_script_path,
        working_dir=eff_working_dir,
    )
    exec_env = _merge_pythonpath_env(py_path_entries)

    kicad_cli = _discover_kicad_cli_binary()
    act = action.strip().lower() or "inspect"
    uses_kiutils = "kiutils" in python_or_sexpr or "skidl" in python_or_sexpr
    uses_kipy = bool(re.search(r"\bkipy\b", python_or_sexpr))
    explicit_pcbnew_ref = bool(re.search(r"\bpcbnew\b", python_or_sexpr))
    needs_python = (
        act == "create_or_edit"
        and bool(python_or_sexpr.strip())
        and not python_or_sexpr.lstrip().startswith("(kicad_pcb")
    )
    pcbnew_py = ""
    kiutils_py = ""
    kipy_py = ""
    kicad_ipc_socket = ""
    kicad_python_backend = ""
    if needs_python:
      if uses_kiutils:
        kiutils_py = self._find_python_with_module("kiutils")
        if not kiutils_py:
          return self._unavailable_response(
              "kicad_pcb_and_drc",
              "kiutils",
              "Python library `kiutils` / `skidl` is not installed in the CAD"
              " venv.",
          )
        kicad_python_backend = "kiutils"
      elif uses_kipy:
        kipy_py = self._find_python_with_module("kipy")
        kicad_ipc_socket = _detect_kicad_ipc_socket()
        if not kipy_py:
          return self._unavailable_response(
              "kicad_pcb_and_drc",
              "kipy",
              "KiCad IPC Python client (`kipy` / `kicad-python`) is not"
              " installed.",
          )
        kicad_python_backend = "kipy_ipc"
      else:
        pcbnew_py = self._find_python_with_module("pcbnew")
        if pcbnew_py:
          kicad_python_backend = "pcbnew"
        else:
          # KiCad 11+ removed SWIG `pcbnew`: detect cleanly and fall back to
          # `kipy` (when IPC socket is active) or `kiutils` + `kicad-cli`.
          kipy_py = self._find_python_with_module("kipy")
          kicad_ipc_socket = _detect_kicad_ipc_socket()
          kiutils_py = self._find_python_with_module("kiutils")
          if explicit_pcbnew_ref:
            fallbacks = [
                fb
                for fb, ok in (
                    ("kiutils", bool(kiutils_py)),
                    ("kipy", bool(kipy_py and kicad_ipc_socket)),
                    ("kicad-cli", bool(kicad_cli)),
                )
                if ok
            ]
            return {
                "status": "error",
                "ok": False,
                "tool": "kicad_pcb_and_drc",
                "error_code": "kicad_pcbnew_removed_in_kicad11",
                "available_fallbacks": fallbacks,
                "error": (
                    "KiCad SWIG `pcbnew` module is not installed (removed in"
                    " KiCad 11+). Rewrite the script using `kiutils` +"
                    " `kicad-cli` or `kipy` IPC instead of `import pcbnew`."
                ),
            }
          if kipy_py and kicad_ipc_socket:
            kicad_python_backend = "kipy_ipc"
          elif kiutils_py:
            kicad_python_backend = "kiutils_fallback"
          else:
            return self._unavailable_response(
                "kicad_pcb_and_drc",
                "kiutils",
                "KiCad `pcbnew` is absent (removed in KiCad 11+) and neither"
                " `kiutils` nor `kipy` (with an active KiCad IPC socket) is"
                " available.",
            )
    if not kicad_cli:
      return self._unavailable_response(
          "kicad_pcb_and_drc",
          "kicad-cli",
          "KiCad CLI (`kicad-cli`) is not installed on this host.",
      )

    resolved_pcb = (
        pcb_file_path.strip()
        or pcb_path.strip()
        or kicad_pcb_path.strip()
        or str(kwargs.get("pcb_path", "")).strip()
        or str(kwargs.get("kicad_pcb_path", "")).strip()
        or self.active_pcb_path
    )
    if not resolved_pcb:
      resolved_pcb = os.path.join(
          eff_working_dir or self.scratch_dir, "board.kicad_pcb"
      )
    elif not os.path.isabs(resolved_pcb):
      wd_cand = (
          os.path.join(eff_working_dir, resolved_pcb) if eff_working_dir else ""
      )
      cand = os.path.join(self.scratch_dir, resolved_pcb)
      if wd_cand and (
          os.path.isfile(wd_cand)
          or (act == "create_or_edit" and not os.path.isfile(cand))
      ):
        resolved_pcb = wd_cand
      elif (
          os.path.isfile(cand)
          or act == "create_or_edit"
          or create_sample_if_missing
          or not os.path.isfile(resolved_pcb)
      ):
        resolved_pcb = cand

    if act in ("erc", "run_erc"):
      raw_sch = (
          sch_file_path.strip()
          or str(kwargs.get("schematic_path") or "").strip()
      )
      if not raw_sch and resolved_pcb.lower().endswith(".kicad_sch"):
        raw_sch = resolved_pcb
      if raw_sch:
        exp_sch = os.path.expanduser(raw_sch)
        if os.path.isabs(exp_sch):
          resolved_sch = os.path.abspath(exp_sch)
        else:
          sch_cands = []
          if eff_working_dir:
            sch_cands.append(
                os.path.abspath(os.path.join(eff_working_dir, exp_sch))
            )
          sch_cands.append(
              os.path.abspath(os.path.join(self.scratch_dir, exp_sch))
          )
          sch_cands.append(os.path.abspath(exp_sch))
          resolved_sch = next(
              (p for p in sch_cands if os.path.isfile(p)), sch_cands[0]
          )
      else:
        resolved_sch = os.path.splitext(resolved_pcb)[0] + ".kicad_sch"

      if not os.path.isfile(resolved_sch):
        return {
            "status": "error",
            "ok": False,
            "tool": "kicad_pcb_and_drc",
            "action": "erc",
            "sch_file_path": resolved_sch,
            "error_code": "file_not_found",
            "error": f"KiCad schematic file not found: {resolved_sch!r}.",
        }
      sch_stem = os.path.splitext(os.path.basename(resolved_sch))[0]
      erc_json_path = os.path.join(self.scratch_dir, f"{sch_stem}_erc.json")
      if os.path.isfile(erc_json_path):
        try:
          os.remove(erc_json_path)
        except OSError:
          pass
      erc_proc, erc_timeout = self.run_cmd_checked(
          [
              kicad_cli,
              "sch",
              "erc",
              "--format",
              "json",
              "--severity-all",
              "--units",
              "mm",
              "--output",
              erc_json_path,
              resolved_sch,
          ],
          tool_name="kicad_pcb_and_drc",
          cwd=eff_working_dir or os.path.dirname(resolved_sch),
          timeout_s=eff_timeout_s,
          stage="kicad_erc",
          remediation=(
              "Re-run `kicad_pcb_and_drc(action='erc', ...)` with a larger"
              f" `timeout_s` (up to {int(MAX_KICAD_STAGE_TIMEOUT_S)}s)."
          ),
      )
      if erc_timeout is not None:
        return erc_timeout
      assert erc_proc is not None
      erc_exit_code = int(erc_proc.returncode)
      erc_data: dict[str, Any] | None = None
      if erc_exit_code == 0 and os.path.isfile(erc_json_path):
        try:
          parsed_erc = json.loads(
              pathlib.Path(erc_json_path).read_text(encoding="utf-8")
          )
          if isinstance(parsed_erc, dict):
            erc_data = parsed_erc
        except (OSError, ValueError):
          erc_data = None
      if erc_data is None:
        erc_err = format_subprocess_error_message(
            f"KiCad ERC (`kicad-cli sch erc`) failed (exit_code={erc_exit_code}"
            + (
                ", no valid ERC JSON written"
                if not os.path.isfile(erc_json_path)
                else ", invalid ERC JSON"
            )
            + ").",
            erc_proc.stderr,
            erc_proc.stdout,
        )
        return {
            "status": "error",
            "ok": False,
            "tool": "kicad_pcb_and_drc",
            "stage": "kicad_erc",
            "kernel": "kicad_cli",
            "action": "erc",
            "sch_file_path": resolved_sch,
            "erc_failed": True,
            "erc_clean": False,
            "exit_code": erc_exit_code,
            "stderr": erc_proc.stderr[-2000:],
            "stdout": erc_proc.stdout[-2000:],
            "error": erc_err,
        }
      all_erc_violations: list[dict[str, Any]] = []
      top_viols = erc_data.get("violations")
      if isinstance(top_viols, list):
        all_erc_violations.extend(v for v in top_viols if isinstance(v, dict))
      for sheet in erc_data.get("sheets") or []:
        if not isinstance(sheet, dict):
          continue
        sheet_path = str(sheet.get("path") or "")
        for viol in sheet.get("violations") or []:
          if isinstance(viol, dict):
            v_copy = dict(viol)
            if sheet_path and "sheet" not in v_copy:
              v_copy["sheet"] = sheet_path
            all_erc_violations.append(v_copy)
      error_count = sum(
          1
          for v in all_erc_violations
          if str(v.get("severity") or "").lower() == "error"
      )
      warning_count = sum(
          1
          for v in all_erc_violations
          if str(v.get("severity") or "").lower() == "warning"
      )
      active_erc_violations = [
          v
          for v in all_erc_violations
          if str(v.get("severity") or "").lower() != "exclusion"
      ]
      erc_summary = {
          "erc_report_json": erc_json_path,
          "erc_failed": False,
          "exit_code": erc_exit_code,
          "violation_count": len(active_erc_violations),
          "error_count": error_count,
          "warning_count": warning_count,
          "erc_clean": len(active_erc_violations) == 0,
          "violations": active_erc_violations[:50],
      }
      self.jobs_completed += 1
      return {
          "status": "ok",
          "kernel": "kicad_cli",
          "action": "erc",
          "sch_file_path": resolved_sch,
          "erc": erc_summary,
          "erc_failed": False,
          "erc_clean": erc_summary["erc_clean"],
          "violation_count": erc_summary["violation_count"],
          "error_count": error_count,
          "warning_count": warning_count,
          "violations": erc_summary["violations"],
      }

    if (
        create_sample_if_missing or kwargs.get("create_sample_if_missing")
    ) and not os.path.isfile(resolved_pcb):
      bw = float(board_width_mm or kwargs.get("board_width_mm") or 68.0)
      bh = float(board_height_mm or kwargs.get("board_height_mm") or 44.0)
      sample_sexpr = f"""(kicad_pcb
  (version 20240108)
  (generator "gemcad")
  (generator_version "10.0")
  (general (thickness 1.6))
  (paper "A4")
  (layers
    (0 "F.Cu" signal)
    (31 "B.Cu" signal)
    (36 "B.SilkS" user "B.Silkscreen")
    (37 "F.SilkS" user "F.Silkscreen")
    (38 "B.Mask" user)
    (39 "F.Mask" user)
    (44 "Edge.Cuts" user)
  )
  (setup (pad_to_mask_clearance 0))
  (net 0 "")
  (net 1 "VIN")
  (net 2 "SW")
  (net 3 "VOUT")
  (net 4 "GND")
  (gr_rect (start 0 0) (end {bw} {bh}) (stroke (width 0.15) (type solid)) (fill none) (layer "Edge.Cuts"))
  (gr_text "GEMCAD 12V-5V BUCK CONVERTER REV A" (at {bw/2.0:.1f} 4.5 0) (layer "F.SilkS") (effects (font (size 1.5 1.5) (thickness 0.25))))
  (footprint "GemCAD:CONN_2P" (layer "F.Cu") (at 10 22)
    (fp_text reference "J1" (at 0 -6) (layer "F.SilkS") (effects (font (size 1.2 1.2) (thickness 0.2))))
    (fp_text value "VIN_12V" (at 0 6) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" thru_hole rect (at 0 -2.5) (size 2.4 2.4) (drill 1.1) (layers "*.Cu" "*.Mask") (net 1 "VIN"))
    (pad "2" thru_hole circle (at 0 2.5) (size 2.4 2.4) (drill 1.1) (layers "*.Cu" "*.Mask") (net 4 "GND"))
  )
  (footprint "GemCAD:BUCK_SOIC" (layer "F.Cu") (at 24 22)
    (fp_text reference "U1" (at 0 -5.5) (layer "F.SilkS") (effects (font (size 1.2 1.2) (thickness 0.2))))
    (fp_text value "TPS54302" (at 0 5.5) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" smd rect (at -2.5 -2.5) (size 2.2 1.4) (layers "F.Cu" "F.Mask") (net 1 "VIN"))
    (pad "2" smd rect (at 2.5 -2.5) (size 2.2 1.4) (layers "F.Cu" "F.Mask") (net 2 "SW"))
    (pad "3" smd rect (at 0 2.5) (size 2.2 1.4) (layers "F.Cu" "F.Mask") (net 4 "GND"))
  )
  (footprint "GemCAD:IND_SMD" (layer "F.Cu") (at 40 19.5)
    (fp_text reference "L1" (at 0 -4.5) (layer "F.SilkS") (effects (font (size 1.2 1.2) (thickness 0.2))))
    (fp_text value "22uH" (at 0 4.5) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" smd rect (at -3.0 0) (size 2.6 2.8) (layers "F.Cu" "F.Mask") (net 2 "SW"))
    (pad "2" smd rect (at 3.0 0) (size 2.6 2.8) (layers "F.Cu" "F.Mask") (net 3 "VOUT"))
  )
  (footprint "GemCAD:CAP_0805" (layer "F.Cu") (at 48 22)
    (fp_text reference "C1" (at 0 -5.5) (layer "F.SilkS") (effects (font (size 1.2 1.2) (thickness 0.2))))
    (fp_text value "47uF" (at 0 5.5) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" smd rect (at 0 -2.5) (size 2.0 1.6) (layers "F.Cu" "F.Mask") (net 3 "VOUT"))
    (pad "2" smd rect (at 0 2.5) (size 2.0 1.6) (layers "F.Cu" "F.Mask") (net 4 "GND"))
  )
  (footprint "GemCAD:CONN_2P" (layer "F.Cu") (at 58 22)
    (fp_text reference "J2" (at 0 -6) (layer "F.SilkS") (effects (font (size 1.2 1.2) (thickness 0.2))))
    (fp_text value "VOUT_5V" (at 0 6) (layer "F.SilkS") (effects (font (size 1.0 1.0) (thickness 0.15))))
    (pad "1" thru_hole rect (at 0 -2.5) (size 2.4 2.4) (drill 1.1) (layers "*.Cu" "*.Mask") (net 3 "VOUT"))
    (pad "2" thru_hole circle (at 0 2.5) (size 2.4 2.4) (drill 1.1) (layers "*.Cu" "*.Mask") (net 4 "GND"))
  )
  (segment (start 10 19.5) (end 21.5 19.5) (width 0.8) (layer "F.Cu") (net 1))
  (segment (start 26.5 19.5) (end 37.0 19.5) (width 0.8) (layer "F.Cu") (net 2))
  (segment (start 43.0 19.5) (end 48.0 19.5) (width 0.8) (layer "F.Cu") (net 3))
  (segment (start 48.0 19.5) (end 58.0 19.5) (width 0.8) (layer "F.Cu") (net 3))
  (segment (start 10 24.5) (end 24.0 24.5) (width 0.8) (layer "F.Cu") (net 4))
  (segment (start 24.0 24.5) (end 48.0 24.5) (width 0.8) (layer "F.Cu") (net 4))
  (segment (start 48.0 24.5) (end 58.0 24.5) (width 0.8) (layer "F.Cu") (net 4))
)
"""
      os.makedirs(os.path.dirname(os.path.abspath(resolved_pcb)), exist_ok=True)
      pathlib.Path(resolved_pcb).write_text(sample_sexpr, encoding="utf-8")
      pro_path = os.path.splitext(resolved_pcb)[0] + ".kicad_pro"
      if not os.path.isfile(pro_path):
        pathlib.Path(pro_path).write_text(
            json.dumps({
                "board": {
                    "design_settings": {
                        "rule_severities": {
                            "lib_footprint_issues": "ignore",
                            "lib_footprint_mismatch": "ignore",
                        }
                    }
                }
            }),
            encoding="utf-8",
        )

    if (
        act in ("create_or_edit", "create", "edit")
        and not python_or_sexpr.strip()
    ):
      if os.path.isfile(resolved_pcb):
        has_gerber_req = bool(
            export_gerber_dir or kwargs.get("export_gerber_dir")
        )
        has_render_or_step_req = bool(
            (export_step is True)
            or export_step_path
            or kwargs.get("export_step_path")
            or render_png_path
            or kwargs.get("render_png_path")
        )
        if has_gerber_req:
          act = "export_manufacturing"
        elif has_render_or_step_req:
          act = "render_and_export"
        else:
          act = "run_drc"

    def _kicad_stage_remediation(stage_name: str) -> str:
      return (
          f"KiCad stage {stage_name!r} exceeded {round(eff_timeout_s, 1)}s."
          " Re-run `kicad_pcb_and_drc` with a larger `timeout_s` (up to"
          f" {int(MAX_KICAD_STAGE_TIMEOUT_S)}s), or isolate DRC from STEP/3D"
          " export (`action='run_drc'`, `export_step=False`) on dense"
          " multi-layer PCBs."
      )

    def _enrich_kicad_timeout(
        err_payload: dict[str, Any],
        stage_name: str,
        summary: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
      enriched = dict(err_payload)
      enriched["stage"] = enriched.get("stage") or stage_name
      enriched["action"] = act
      enriched["pcb_file_path"] = resolved_pcb
      enriched["effective_timeout_s"] = eff_timeout_s
      if summary:
        enriched["board_summary"] = summary
      enriched.setdefault("remediation", _kicad_stage_remediation(stage_name))
      return enriched

    if act == "create_or_edit":
      if not python_or_sexpr.strip():
        return {
            "status": "error",
            "tool": "kicad_pcb_and_drc",
            "error": (
                "`python_or_sexpr` is required when action='create_or_edit'"
                " and no existing `.kicad_pcb` file is present."
            ),
        }
      if python_or_sexpr.lstrip().startswith("(kicad_pcb"):
        os.makedirs(
            os.path.dirname(os.path.abspath(resolved_pcb)), exist_ok=True
        )
        pathlib.Path(resolved_pcb).write_text(python_or_sexpr, encoding="utf-8")
      elif kicad_python_backend in ("kiutils", "kiutils_fallback", "kipy_ipc"):
        runner_py = (
            kipy_py if kicad_python_backend == "kipy_ipc" else kiutils_py
        )
        driver_prefix = (
            "_kipy_driver"
            if kicad_python_backend == "kipy_ipc"
            else "_kiutils_driver"
        )
        code_fname = resolved_script_path or (
            "<kipy_user_code>"
            if kicad_python_backend == "kipy_ipc"
            else "<kiutils_user_code>"
        )
        drv_path = os.path.join(
            self.scratch_dir, f"{driver_prefix}_{uuid.uuid4().hex[:10]}.py"
        )
        drv_code = (
            _get_kicad_routing_helpers_src() + "\n" + textwrap.dedent(f"""\
                import sys
                for _gemcad_pp in reversed({py_path_entries!r}):
                  if _gemcad_pp and _gemcad_pp not in sys.path:
                    sys.path.insert(0, _gemcad_pp)
                pcb_path = {resolved_pcb!r}
                ns = {{
                    "__name__": "__main__",
                    "pcb_path": pcb_path,
                    "work_dir": {(eff_working_dir or self.scratch_dir)!r},
                    "kicad_ipc_socket": {kicad_ipc_socket!r},
                    "simplify_collinear_and_chamfer_45": simplify_collinear_and_chamfer_45,
                    "route_octilinear_clean": route_octilinear_clean,
                }}
                if {bool(resolved_script_path)!r}:
                  ns["__file__"] = {resolved_script_path!r}
                exec(compile({python_or_sexpr!r}, {code_fname!r}, "exec"), ns)
                board_obj = ns.get("board")
                if board_obj is not None and hasattr(board_obj, "to_file"):
                  _coalesce_kiutils_staircase_traces(board_obj)
                  _ensure_kiutils_tstamps(board_obj)
                  board_obj.to_file(pcb_path)
                """)
        )
        pathlib.Path(drv_path).write_text(drv_code, encoding="utf-8")
        stage_lbl = (
            "kipy_script"
            if kicad_python_backend == "kipy_ipc"
            else "kiutils_script"
        )
        py_proc, timeout_err = self.run_cmd_checked(
            [runner_py, drv_path],
            tool_name="kicad_pcb_and_drc",
            cwd=eff_working_dir,
            env=exec_env,
            timeout_s=eff_timeout_s,
            stage=stage_lbl,
            remediation=_kicad_stage_remediation(stage_lbl),
        )
        if timeout_err is not None:
          return _enrich_kicad_timeout(timeout_err, stage_lbl)
        assert py_proc is not None
        if py_proc.returncode != 0 or not os.path.isfile(resolved_pcb):
          return {
              "status": "error",
              "tool": "kicad_pcb_and_drc",
              "kicad_python_backend": kicad_python_backend,
              "exit_code": py_proc.returncode,
              "stdout": py_proc.stdout[-2000:],
              "stderr": py_proc.stderr[-2000:],
              "error": format_subprocess_error_message(
                  f"KiCad `{kicad_python_backend}` script execution failed.",
                  py_proc.stderr,
                  py_proc.stdout,
              ),
          }
      else:
        code_fname = resolved_script_path or "<pcbnew_user_code>"
        drv_path = os.path.join(
            self.scratch_dir, f"_pcbnew_driver_{uuid.uuid4().hex[:10]}.py"
        )
        drv_code = (
            _get_kicad_routing_helpers_src() + "\n" + textwrap.dedent(f"""\
                import os
                import sys
                for _gemcad_pp in reversed({py_path_entries!r}):
                  if _gemcad_pp and _gemcad_pp not in sys.path:
                    sys.path.insert(0, _gemcad_pp)
                import pcbnew

                pcb_path = {resolved_pcb!r}
                board = pcbnew.LoadBoard(pcb_path) if os.path.isfile(pcb_path) else pcbnew.NewBoard(pcb_path)
                ns = {{
                    "__name__": "__main__",
                    "pcbnew": pcbnew,
                    "board": board,
                    "pcb_path": pcb_path,
                    "work_dir": {(eff_working_dir or self.scratch_dir)!r},
                    "simplify_collinear_and_chamfer_45": simplify_collinear_and_chamfer_45,
                    "route_octilinear_clean": route_octilinear_clean,
                }}
                if {bool(resolved_script_path)!r}:
                  ns["__file__"] = {resolved_script_path!r}
                exec(compile({python_or_sexpr!r}, {code_fname!r}, "exec"), ns)
                board = ns.get("board") or board
                try:
                  pcbnew.SaveBoard(pcb_path, board, True)
                except TypeError:
                  pcbnew.SaveBoard(pcb_path, board)
                """)
        )
        pathlib.Path(drv_path).write_text(drv_code, encoding="utf-8")
        py_proc, timeout_err = self.run_cmd_checked(
            [pcbnew_py, drv_path],
            tool_name="kicad_pcb_and_drc",
            cwd=eff_working_dir,
            env=exec_env,
            timeout_s=eff_timeout_s,
            stage="pcbnew_script",
            remediation=_kicad_stage_remediation("pcbnew_script"),
        )
        if timeout_err is not None:
          return _enrich_kicad_timeout(timeout_err, "pcbnew_script")
        assert py_proc is not None
        if py_proc.returncode != 0 or not os.path.isfile(resolved_pcb):
          return {
              "status": "error",
              "tool": "kicad_pcb_and_drc",
              "kicad_python_backend": "pcbnew",
              "exit_code": py_proc.returncode,
              "stdout": py_proc.stdout[-2000:],
              "stderr": py_proc.stderr[-2000:],
              "error": format_subprocess_error_message(
                  "KiCad `pcbnew` script execution failed.",
                  py_proc.stderr,
                  py_proc.stdout,
              ),
          }

    if not os.path.isfile(resolved_pcb):
      return {
          "status": "error",
          "tool": "kicad_pcb_and_drc",
          "error": f"KiCad PCB file not found: {resolved_pcb!r}.",
      }
    pro_path = os.path.splitext(resolved_pcb)[0] + ".kicad_pro"
    if write_project_file:
      pro_data: dict[str, Any] = {}
      if os.path.isfile(pro_path):
        try:
          loaded_pro = json.loads(
              pathlib.Path(pro_path).read_text(encoding="utf-8")
          )
          if isinstance(loaded_pro, dict):
            pro_data = loaded_pro
        except (OSError, ValueError):
          pro_data = {}
      board_sec = pro_data.setdefault("board", {})
      if not isinstance(board_sec, dict):
        board_sec = {}
        pro_data["board"] = board_sec
      ds_sec = board_sec.setdefault("design_settings", {})
      if not isinstance(ds_sec, dict):
        ds_sec = {}
        board_sec["design_settings"] = ds_sec
      rs_sec = ds_sec.setdefault("rule_severities", {})
      if not isinstance(rs_sec, dict):
        rs_sec = {}
        ds_sec["rule_severities"] = rs_sec
      rs_sec["lib_footprint_issues"] = "ignore"
      rs_sec["lib_footprint_mismatch"] = "ignore"
      pathlib.Path(pro_path).write_text(
          json.dumps(pro_data, indent=2),
          encoding="utf-8",
      )

    pcb_text = pathlib.Path(resolved_pcb).read_text(
        encoding="utf-8", errors="replace"
    )
    board_summary = {
        "footprint_count": len(
            re.findall(r"\(\s*(?:footprint|module)\b", pcb_text)
        ),
        "net_count": len(re.findall(r"\(\s*net\s+\d+\s+", pcb_text)),
        "track_segment_count": len(re.findall(r"\(\s*segment\b", pcb_text)),
        "via_count": len(re.findall(r"\(\s*via\b", pcb_text)),
        "edge_cut_primitives": len(
            re.findall(r'layer\s+"Edge\.Cuts"', pcb_text)
        ),
    }

    stem = os.path.splitext(os.path.basename(resolved_pcb))[0]
    drc_json_path = os.path.join(self.scratch_dir, f"{stem}_drc.json")
    drc_summary: dict[str, Any] = {}
    drc_failed = False
    drc_error = ""
    drc_exit_code = 0
    if act in (
        "inspect",
        "create_or_edit",
        "drc",
        "run_drc",
        "render_and_export",
        "export_manufacturing",
    ):
      if os.path.isfile(drc_json_path):
        try:
          os.remove(drc_json_path)
        except OSError:
          pass
      sibling_sch = os.path.splitext(resolved_pcb)[0] + ".kicad_sch"
      eff_schematic_parity = (
          os.path.isfile(sibling_sch)
          if schematic_parity is None
          else bool(schematic_parity)
      )
      drc_cmd: list[str] = [
          kicad_cli,
          "pcb",
          "drc",
          "--format",
          "json",
          "--severity-all",
          "--units",
          "mm",
      ]
      if refill_zones:
        drc_cmd.append("--refill-zones")
      if eff_schematic_parity:
        drc_cmd.append("--schematic-parity")
      drc_cmd.extend(["--output", drc_json_path, resolved_pcb])
      kicad_cli_cwd = eff_working_dir or os.path.dirname(
          os.path.abspath(resolved_pcb)
      )
      drc_proc, drc_timeout = self.run_cmd_checked(
          drc_cmd,
          tool_name="kicad_pcb_and_drc",
          cwd=kicad_cli_cwd,
          timeout_s=eff_timeout_s,
          stage="kicad_drc",
          remediation=_kicad_stage_remediation("kicad_drc"),
      )
      if drc_timeout is not None:
        return _enrich_kicad_timeout(drc_timeout, "kicad_drc", board_summary)
      assert drc_proc is not None
      for _ in range(2):
        combined_err = (
            f"{drc_proc.stderr or ''}\n{drc_proc.stdout or ''}".lower()
        )
        if not (
            drc_proc.returncode != 0
            and not os.path.isfile(drc_json_path)
            and any(
                tok in combined_err
                for tok in (
                    "unknown argument",
                    "unknown option",
                    "unrecognized",
                    "invalid option",
                    "unexpected argument",
                )
            )
        ):
          break
        retry_cmd = [
            arg
            for arg in drc_cmd
            if not (
                (arg == "--refill-zones" and "refill-zones" in combined_err)
                or (
                    arg == "--schematic-parity"
                    and "schematic-parity" in combined_err
                )
            )
        ]
        if retry_cmd == drc_cmd:
          retry_cmd = [
              arg
              for arg in drc_cmd
              if arg not in ("--refill-zones", "--schematic-parity")
          ]
        if retry_cmd == drc_cmd:
          break
        drc_cmd = retry_cmd
        drc_proc, drc_timeout = self.run_cmd_checked(
            drc_cmd,
            tool_name="kicad_pcb_and_drc",
            cwd=kicad_cli_cwd,
            timeout_s=eff_timeout_s,
            stage="kicad_drc",
            remediation=_kicad_stage_remediation("kicad_drc"),
        )
        if drc_timeout is not None:
          return _enrich_kicad_timeout(drc_timeout, "kicad_drc", board_summary)
        assert drc_proc is not None
      drc_exit_code = int(drc_proc.returncode)
      drc_data: dict[str, Any] | None = None
      if drc_exit_code == 0 and os.path.isfile(drc_json_path):
        try:
          parsed_drc = json.loads(
              pathlib.Path(drc_json_path).read_text(encoding="utf-8")
          )
          if isinstance(parsed_drc, dict):
            drc_data = parsed_drc
        except (OSError, ValueError):
          drc_data = None
      if drc_data is not None:
        violations = drc_data.get("violations") or []
        unconnected = drc_data.get("unconnected_items") or []
        parity_items = drc_data.get("schematic_parity") or []
        drc_summary = {
            "drc_report_json": drc_json_path,
            "drc_failed": False,
            "exit_code": drc_exit_code,
            "violation_count": len(violations),
            "unconnected_count": len(unconnected),
            "schematic_parity_count": len(parity_items),
            "drc_clean": (
                len(violations) == 0
                and len(unconnected) == 0
                and len(parity_items) == 0
            ),
            "violations": violations[:25],
            "unconnected_items": unconnected[:25],
            "schematic_parity": parity_items[:25],
        }
      else:
        drc_failed = True
        drc_error = format_subprocess_error_message(
            f"KiCad DRC (`kicad-cli pcb drc`) failed (exit_code={drc_exit_code}"
            + (
                ", no valid DRC JSON written"
                if not os.path.isfile(drc_json_path)
                else ", invalid DRC JSON"
            )
            + ").",
            drc_proc.stderr,
            drc_proc.stdout,
        )
        drc_summary = {
            "drc_failed": True,
            "drc_clean": False,
            "violation_count": None,
            "unconnected_count": None,
            "exit_code": drc_exit_code,
            "stderr": drc_proc.stderr[-1000:],
            "stdout": drc_proc.stdout[-1000:],
            "error": drc_error,
        }
        return {
            "status": "error",
            "tool": "kicad_pcb_and_drc",
            "stage": "kicad_drc",
            "kernel": "kicad_cli",
            "action": act,
            "pcb_file_path": resolved_pcb,
            "board_summary": board_summary,
            "drc": drc_summary,
            "drc_failed": True,
            "drc_clean": False,
            "violation_count": None,
            "unconnected_count": None,
            "exit_code": drc_exit_code,
            "stderr": drc_proc.stderr[-2000:],
            "stdout": drc_proc.stdout[-2000:],
            "error": drc_error,
        }

    is_drc_only = act in ("drc", "run_drc")
    eff_export_step = (
        (not is_drc_only) if export_step is None else bool(export_step)
    )
    step_out = ""
    tgt_step = export_step_path or kwargs.get("export_step_path")
    cand_step = ""
    if eff_export_step or tgt_step:
      cand_step = (
          tgt_step
          if tgt_step
          else os.path.join(self.scratch_dir, f"{stem}_pcb.step")
      )
      os.makedirs(os.path.dirname(os.path.abspath(cand_step)), exist_ok=True)

    gerber_dir = ""
    tgt_gerb = export_gerber_dir or kwargs.get("export_gerber_dir")
    cand_gerb = ""
    if act == "export_manufacturing" or tgt_gerb:
      cand_gerb = (
          tgt_gerb
          if tgt_gerb
          else os.path.join(self.scratch_dir, f"{stem}_gerbers")
      )
      os.makedirs(cand_gerb, exist_ok=True)

    tgt_png = render_png_path or kwargs.get("render_png_path")
    render_3d_opt = kwargs.get("render_3d")
    should_render_3d = (
        bool(render_3d_opt)
        if render_3d_opt is not None
        else (bool(tgt_png) or not is_drc_only)
    )
    render_png = ""
    cand_render_png = ""
    if should_render_3d:
      cand_render_png = (
          tgt_png
          if tgt_png
          else os.path.join(self.scratch_dir, f"{stem}_pcb_3d.png")
      )
      os.makedirs(
          os.path.dirname(os.path.abspath(cand_render_png)), exist_ok=True
      )

    # Run independent read-only post-DRC kicad-cli stages concurrently.
    post_drc_stages: list[tuple[str, list[str], Mapping[str, str] | None]] = []
    if cand_step:
      post_drc_stages.append((
          "kicad_export_step",
          [
              kicad_cli,
              "pcb",
              "export",
              "step",
              "--subst-models",
              "--force",
              "-o",
              cand_step,
              resolved_pcb,
          ],
          None,
      ))
    if cand_gerb:
      post_drc_stages.append((
          "kicad_export_gerbers",
          [
              kicad_cli,
              "pcb",
              "export",
              "gerbers",
              "-o",
              f"{cand_gerb}/",
              resolved_pcb,
          ],
          None,
      ))
      post_drc_stages.append((
          "kicad_export_drill",
          [
              kicad_cli,
              "pcb",
              "export",
              "drill",
              "-o",
              f"{cand_gerb}/",
              resolved_pcb,
          ],
          None,
      ))
    if cand_render_png:
      render_cmd, gui_env = _wrap_headless_gui_cmd([
          kicad_cli,
          "pcb",
          "render",
          "--side",
          "top",
          "--width",
          "1200",
          "--height",
          "900",
          "-o",
          cand_render_png,
          resolved_pcb,
      ])
      post_drc_stages.append(("kicad_render_3d", render_cmd, gui_env))

    stage_results: dict[
        str,
        tuple[subprocess.CompletedProcess[str] | None, dict[str, Any] | None],
    ] = {}
    post_drc_cwd = eff_working_dir or os.path.dirname(
        os.path.abspath(resolved_pcb)
    )
    if len(post_drc_stages) == 1:
      st_name, st_cmd, st_env = post_drc_stages[0]
      run_kw: dict[str, Any] = {
          "tool_name": "kicad_pcb_and_drc",
          "cwd": post_drc_cwd,
          "timeout_s": eff_timeout_s,
          "stage": st_name,
          "remediation": _kicad_stage_remediation(st_name),
      }
      if st_env is not None:
        run_kw["env"] = st_env
      stage_results[st_name] = self.run_cmd_checked(st_cmd, **run_kw)
    elif len(post_drc_stages) > 1:
      parent_cancel = get_active_cancel_event()
      sibling_abort = threading.Event()
      done_all = threading.Event()
      forwarder: threading.Thread | None = None
      if parent_cancel is not None:
        if parent_cancel.is_set():
          sibling_abort.set()
        else:

          def _forward_parent_cancel() -> None:
            while not done_all.is_set():
              if parent_cancel.wait(timeout=0.05):
                sibling_abort.set()
                return

          forwarder = threading.Thread(
              target=_forward_parent_cancel, daemon=True
          )
          forwarder.start()

      def _run_post_drc_stage(
          st_name: str,
          st_cmd: list[str],
          st_env: Mapping[str, str] | None,
      ) -> tuple[
          subprocess.CompletedProcess[str] | None, dict[str, Any] | None
      ]:
        prev_cancel = set_active_cancel_event(sibling_abort)
        try:
          run_kw: dict[str, Any] = {
              "tool_name": "kicad_pcb_and_drc",
              "cwd": post_drc_cwd,
              "timeout_s": eff_timeout_s,
              "stage": st_name,
              "remediation": _kicad_stage_remediation(st_name),
          }
          if st_env is not None:
            run_kw["env"] = st_env
          proc_res, err_res = self.run_cmd_checked(st_cmd, **run_kw)
          if err_res is not None and (
              err_res.get("cancelled") or st_name != "kicad_render_3d"
          ):
            sibling_abort.set()
          return proc_res, err_res
        finally:
          set_active_cancel_event(prev_cancel)

      try:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(4, len(post_drc_stages))
        ) as pool:
          future_map = {
              st_name: pool.submit(_run_post_drc_stage, st_name, st_cmd, st_env)
              for st_name, st_cmd, st_env in post_drc_stages
          }
          for st_name, fut in future_map.items():
            stage_results[st_name] = fut.result()
      finally:
        done_all.set()
        if forwarder is not None:
          forwarder.join(timeout=1.0)

    required_stages = (
        "kicad_export_step",
        "kicad_export_gerbers",
        "kicad_export_drill",
    )
    for req_stage in required_stages:
      if req_stage in stage_results:
        _, req_err = stage_results[req_stage]
        if req_err is not None and not req_err.get("cancelled"):
          return _enrich_kicad_timeout(req_err, req_stage, board_summary)
    for req_stage in required_stages:
      if req_stage in stage_results:
        _, req_err = stage_results[req_stage]
        if req_err is not None and req_err.get("cancelled"):
          return _enrich_kicad_timeout(req_err, req_stage, board_summary)
    if "kicad_render_3d" in stage_results:
      _, render_err = stage_results["kicad_render_3d"]
      if render_err is not None and render_err.get("cancelled"):
        return render_err

    if cand_step and "kicad_export_step" in stage_results:
      step_proc, step_timeout = stage_results["kicad_export_step"]
      if (
          step_timeout is None
          and step_proc is not None
          and step_proc.returncode == 0
          and os.path.isfile(cand_step)
      ):
        step_out = cand_step
        self.active_step_path = cand_step

    if cand_gerb:
      gerber_dir = cand_gerb

    if cand_render_png and "kicad_render_3d" in stage_results:
      _, render_timeout = stage_results["kicad_render_3d"]
      if render_timeout is None and os.path.isfile(cand_render_png):
        render_png = cand_render_png

    self.active_pcb_path = resolved_pcb
    self.jobs_completed += 1
    png_paths = [render_png] if render_png else []
    return {
        "status": "ok",
        "kernel": "kicad_cli",
        "action": act,
        **(
            {"kicad_python_backend": kicad_python_backend}
            if kicad_python_backend
            else {}
        ),
        "png_paths": png_paths,
        "pcb_file_path": resolved_pcb,
        "board_summary": board_summary,
        "drc": drc_summary,
        "drc_failed": bool(drc_failed),
        "violation_count": drc_summary.get("violation_count"),
        "unconnected_count": drc_summary.get("unconnected_count"),
        "schematic_parity_count": drc_summary.get("schematic_parity_count"),
        "drc_clean": bool(drc_summary.get("drc_clean", False)),
        "step_path": step_out,
        "step_export_path": step_out,
        "step_verification": (
            verify_step_file_header(step_out) if step_out else {}
        ),
        "gerber_dir": gerber_dir,
        "gerber_export_dir": gerber_dir,
        "viewport_png": render_png,
    }

  def ngspice_run_simulation(
      self,
      netlist_cir: str = "",
      netlist_path: str = "",
      working_dir: str = "",
      preserve_netlist: bool | None = None,
      timeout_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Runs batch Ngspice (`ngspice -b`) circuit simulation and extracts waveforms/metrics.

    Scope & limitations: executes batch SPICE circuit simulation (`.op`, `.dc`,
    `.ac`, `.tran`, `.meas`, multi-corner `.control` scripts) via `ngspice -b`.
    Does NOT perform IC layout DRC/LVS or full-chip electromagnetic extraction.

    Args:
      netlist_cir: Complete inline SPICE circuit netlist (alternative to
        `netlist_path`).
      netlist_path: Optional path to a workspace `.cir`/`.sp`/`.spice`/`.net`
        file to simulate in-place (defaults `working_dir` to the netlist's
        parent directory so relative `.lib`/`.include` PDK paths resolve, and
        defaults `preserve_netlist=True`).
      working_dir: Optional working directory for `ngspice -b` execution.
      preserve_netlist: When True (default when `netlist_path` is passed),
        executes the netlist as-is without auto-injecting `.control/.endc`
        blocks (preserving multi-corner `.control` loops and original file
        contents). When False (default for inline `netlist_cir` without
        `.control`), auto-injects an ASCII rawfile `.control` block.
      timeout_s: Optional execution timeout in seconds (defaults to 120s when
        `None`, configurable via `GEMCAD_NGSPICE_DEFAULT_TIMEOUT_S`, expandable
        when explicitly passed).
      **kwargs: Optional keyword aliases (`spice_netlist`, `netlist`).

    Returns:
      Dictionary with parsed ASCII rawfile plots, per-node voltage/current
      statistics (`min`, `max`, `mean`, `rms`, `peak_to_peak`), `.meas` results,
      and waveform plot PNG (`viewport_png`).
    """
    if not netlist_cir:
      netlist_cir = str(
          kwargs.get("spice_netlist") or kwargs.get("netlist") or ""
      )
    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=netlist_cir,
        file_path=netlist_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="ngspice_run_simulation",
        inline_param_name="netlist_cir",
        file_param_name="netlist_path",
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    netlist_cir = resolved_in.text
    resolved_netlist_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir

    ngspice_bin = _discover_ngspice_binary()
    if not ngspice_bin:
      return self._unavailable_response(
          "ngspice_run_simulation",
          "ngspice",
          "Ngspice CLI (`ngspice`) is not installed on this host.",
      )

    sim_id = f"spice_{os.getpid()}_{uuid.uuid4().hex[:8]}"
    spice_work_dir = tempfile.mkdtemp(prefix=f"{sim_id}_", dir=self.scratch_dir)
    raw_path = os.path.join(spice_work_dir, f"{sim_id}.raw")
    log_path = os.path.join(spice_work_dir, f"{sim_id}.log")

    cleaned_cir = netlist_cir.rstrip()
    has_control = bool(
        re.search(
            r"^\s*\.control\b", cleaned_cir, flags=re.IGNORECASE | re.MULTILINE
        )
    )
    has_meas = bool(
        re.search(
            r"^\s*\.meas(?:ure)?\b",
            cleaned_cir,
            flags=re.IGNORECASE | re.MULTILINE,
        )
    )
    eff_preserve_netlist = (
        bool(preserve_netlist)
        if preserve_netlist is not None
        else bool(resolved_netlist_path)
    )
    if eff_preserve_netlist and resolved_netlist_path:
      # Run the workspace netlist file directly in-place without mutating it.
      # Omit `-r` when `.meas` or `.control` is present because Ngspice skips
      # `.meas` evaluation when `-b -r <raw>` streams directly to disk.
      cir_path = resolved_netlist_path
      use_cli_raw_flag = not (has_meas or has_control)
    elif eff_preserve_netlist:
      cir_path = os.path.join(spice_work_dir, f"{sim_id}.cir")
      pathlib.Path(cir_path).write_text(
          netlist_cir if netlist_cir.endswith("\n") else netlist_cir + "\n",
          encoding="utf-8",
      )
      use_cli_raw_flag = not (has_meas or has_control)
    else:
      cir_path = os.path.join(spice_work_dir, f"{sim_id}.cir")
      if not has_control:
        cleaned_cir = re.sub(
            r"^\s*\.end\b.*$",
            "",
            cleaned_cir,
            flags=re.IGNORECASE | re.MULTILINE,
        ).rstrip()
        escaped_raw = raw_path.replace("\\", "/")
        cleaned_cir += (
            "\n.control\n"
            "set filetype=ascii\n"
            "run\n"
            f"write {escaped_raw}\n"
            "quit\n"
            ".endc\n"
            ".end\n"
        )
      elif not re.search(
          r"^\s*\.end\b", cleaned_cir, flags=re.IGNORECASE | re.MULTILINE
      ):
        cleaned_cir += "\n.end\n"
      else:
        cleaned_cir += "\n"
      pathlib.Path(cir_path).write_text(cleaned_cir, encoding="utf-8")
      use_cli_raw_flag = has_control

    spice_env = dict(os.environ)
    spice_env["SPICE_ASCIIRAWFILE"] = "1"
    ng_args = (
        [ngspice_bin, "-b", "-r", raw_path, "-o", log_path, cir_path]
        if use_cli_raw_flag
        else [ngspice_bin, "-b", "-o", log_path, cir_path]
    )
    eff_timeout_s = _resolve_ngspice_timeout(timeout_s)
    proc, timeout_err = self.run_cmd_checked(
        ng_args,
        tool_name="ngspice_run_simulation",
        cwd=eff_working_dir or spice_work_dir,
        env=spice_env,
        timeout_s=eff_timeout_s,
        stage="ngspice_batch",
        remediation=(
            "Reduce transient stop time, tighten/simplify tolerances, or pass"
            " an explicit higher `timeout_s` (default"
            f" {int(DEFAULT_NGSPICE_TIMEOUT_S)}s)."
        ),
    )
    if timeout_err is not None:
      return _attach_solver_log_tail_on_timeout(timeout_err, (log_path,))
    assert proc is not None
    parsed = parse_ngspice_ascii_raw_and_log(raw_path, log_path)
    if proc.returncode != 0 and parsed["plot_count"] == 0:
      full_log_text = ""
      if os.path.isfile(log_path):
        try:
          full_log_text = pathlib.Path(log_path).read_text(
              encoding="utf-8", errors="replace"
          )
        except OSError:
          full_log_text = parsed.get("log_excerpt", "")
      else:
        full_log_text = parsed.get("log_excerpt", "")
      spice_detail = _extract_ngspice_error_detail(
          proc.stderr, proc.stdout, full_log_text
      )
      if spice_detail:
        error_msg = f"Ngspice batch simulation failed: {spice_detail}"
      else:
        raw_err_lines = "\n".join(
            p for p in (proc.stderr, parsed.get("log_excerpt", "")) if p
        ).splitlines()
        filtered_err_lines = [
            ln
            for ln in raw_err_lines
            if not (
                ".cm couldn't be loaded" in ln.lower()
                or "codemodels" in ln.lower()
                and "couldn't be loaded" in ln.lower()
            )
        ]
        combined_err = "\n".join(filtered_err_lines or raw_err_lines)
        error_msg = format_subprocess_error_message(
            "Ngspice batch simulation failed.", combined_err, proc.stdout
        )
      return {
          "status": "error",
          "tool": "ngspice_run_simulation",
          "exit_code": proc.returncode,
          "stdout": proc.stdout[-1500:],
          "stderr": proc.stderr[-1500:],
          "log_excerpt": parsed.get("log_excerpt", ""),
          "error": error_msg,
      }

    waveform_png = render_ngspice_waveforms_png(
        parsed["plots"],
        os.path.join(spice_work_dir, f"{sim_id}_waveforms.png"),
    )
    with self._state_lock:
      self.jobs_completed += 1
    return {
        "status": "ok",
        "kernel": "ngspice",
        "netlist_path": cir_path,
        "working_dir": eff_working_dir or spice_work_dir,
        "preserve_netlist": eff_preserve_netlist,
        "rawfile_path": raw_path if os.path.isfile(raw_path) else "",
        "logfile_path": log_path if os.path.isfile(log_path) else "",
        **parsed,
        "viewport_png": waveform_png,
    }

  def _convert_step_to_stl_for_blender(
      self, step_path: str, timeout_s: float | None = None
  ) -> str:
    """Tessellates an ISO-10303 `.STEP`/`.STP` file into a binary `.STL` mesh for Blender import."""
    if not os.path.isfile(step_path):
      return ""
    step_abs = os.path.abspath(step_path)
    step_mtime = os.path.getmtime(step_abs)
    step_base_no_ext = os.path.splitext(step_abs)[0]
    stem = os.path.splitext(os.path.basename(step_abs))[0]
    path_tag = hashlib.sha256(step_abs.encode("utf-8")).hexdigest()[:10]
    stl_out = os.path.join(
        self.scratch_dir, f"{stem}_{path_tag}_blender_tess.stl"
    )
    for cand_stl in (
        f"{step_base_no_ext}.stl",
        f"{step_base_no_ext}.STL",
        stl_out,
    ):
      try:
        if (
            os.path.isfile(cand_stl)
            and os.path.getsize(cand_stl) > 84
            and os.path.getmtime(cand_stl) >= step_mtime
        ):
          return os.path.abspath(cand_stl)
      except OSError:
        continue

    ocp_py = (
        self._find_python_with_module("OCP")
        or self._find_python_with_module("build123d")
        or self._find_python_with_module("cadquery")
    )
    if ocp_py:
      call_uid = uuid.uuid4().hex[:10]
      conv_script = os.path.join(
          self.scratch_dir, f"_step_to_stl_{path_tag}_{call_uid}.py"
      )
      conv_src = textwrap.dedent(f"""\
          import os
          step_p = {step_abs!r}
          stl_p = {stl_out!r}
          step_mb = os.path.getsize(step_p) / (1024.0 * 1024.0) if os.path.isfile(step_p) else 0.0
          if step_mb > 10.0:
            lin_def, ang_def = 0.18, 0.35
          elif step_mb > 2.0:
            lin_def, ang_def = 0.12, 0.30
          else:
            lin_def, ang_def = 0.08, 0.25
          done = False
          try:
            from OCP.STEPControl import STEPControl_Reader
            from OCP.IFSelect import IFSelect_RetDone
            from OCP.BRepMesh import BRepMesh_IncrementalMesh
            from OCP.StlAPI import StlAPI_Writer
            reader = STEPControl_Reader()
            if reader.ReadFile(step_p) == IFSelect_RetDone:
              reader.TransferRoots()
              occ_shape = reader.OneShape()
              try:
                BRepMesh_IncrementalMesh(occ_shape, lin_def, False, ang_def, True)
              except TypeError:
                BRepMesh_IncrementalMesh(occ_shape, lin_def, False, ang_def)
              writer = StlAPI_Writer()
              if hasattr(writer, "ASCIIMode"):
                writer.ASCIIMode = False
              writer.Write(occ_shape, stl_p)
              done = os.path.isfile(stl_p) and os.path.getsize(stl_p) > 84
          except Exception:
            pass
          if not done:
            try:
              import build123d as bd
              shp = bd.import_step(step_p)
              bd.export_stl(shp, stl_p, tolerance=lin_def, angular_tolerance=ang_def)
              done = os.path.isfile(stl_p) and os.path.getsize(stl_p) > 84
            except Exception:
              pass
          if not done:
            import cadquery as cq
            wp = cq.importers.importStep(step_p)
            cq.exporters.export(wp, stl_p, exportType="STL", tolerance=lin_def, angularTolerance=ang_def)
          """)
      pathlib.Path(conv_script).write_text(conv_src, encoding="utf-8")
      proc, _ = self.run_cmd_checked(
          [ocp_py, conv_script],
          tool_name="blender_studio_render",
          timeout_s=timeout_s,
          stage="step_to_stl_ocp",
      )
      if (
          proc is not None
          and proc.returncode == 0
          and os.path.isfile(stl_out)
          and os.path.getsize(stl_out) > 84
      ):
        return stl_out

    gmsh_bin = _discover_gmsh_binary()
    if gmsh_bin:
      proc, _ = self.run_cmd_checked(
          [gmsh_bin, step_abs, "-2", "-format", "stl", "-o", stl_out],
          tool_name="blender_studio_render",
          timeout_s=timeout_s,
          stage="step_to_stl_gmsh",
      )
      if (
          proc is not None
          and proc.returncode == 0
          and os.path.isfile(stl_out)
          and os.path.getsize(stl_out) > 84
      ):
        return stl_out
    return ""

  def _convert_step_to_colored_parts_for_blender(
      self,
      step_path: str,
      base_spec: Mapping[str, Any],
      *,
      preserve_step_colors: bool = True,
      timeout_s: float | None = None,
  ) -> list[dict[str, Any]]:
    """Tessellates `.STEP`/`.STP` into per-solid STL specs preserving XCAF RGB colors."""
    step_abs = os.path.abspath(step_path)
    if not os.path.isfile(step_abs):
      return []
    caller_has_color = bool(base_spec.get("color"))
    if not preserve_step_colors:
      tess = self._convert_step_to_stl_for_blender(
          step_abs, timeout_s=timeout_s
      )
      if not tess:
        return []
      out = dict(base_spec)
      out["original_step_path"] = step_abs
      out["path"] = tess
      return [out]

    ocp_py = (
        self._find_python_with_module("OCP")
        or self._find_python_with_module("build123d")
        or self._find_python_with_module("cadquery")
    )
    stem = os.path.splitext(os.path.basename(step_abs))[0]
    path_tag = hashlib.sha256(step_abs.encode("utf-8")).hexdigest()[:10]
    manifest_path = os.path.join(
        self.scratch_dir, f"{stem}_{path_tag}_xcaf_parts.json"
    )
    step_mtime = os.path.getmtime(step_abs)
    extracted_parts: list[dict[str, Any]] = []
    if ocp_py:
      if (
          os.path.isfile(manifest_path)
          and os.path.getmtime(manifest_path) >= step_mtime
      ):
        try:
          cached = json.loads(
              pathlib.Path(manifest_path).read_text(encoding="utf-8")
          )
          if (
              isinstance(cached, list)
              and cached
              and all(
                  isinstance(it, Mapping)
                  and os.path.isfile(str(it.get("path") or ""))
                  for it in cached
              )
          ):
            extracted_parts = [dict(it) for it in cached]
        except ValueError:
          extracted_parts = []
      if not extracted_parts:
        call_uid = uuid.uuid4().hex[:10]
        conv_script = os.path.join(
            self.scratch_dir, f"_step_xcaf_parts_{path_tag}_{call_uid}.py"
        )
        prefix = os.path.join(self.scratch_dir, f"{stem}_{path_tag}")
        conv_src = textwrap.dedent(f"""\
            import json, os
            step_p = {step_abs!r}
            prefix = {prefix!r}
            manifest_p = {manifest_path!r}
            stem_label = {stem!r}
            step_mb = os.path.getsize(step_p) / (1024.0 * 1024.0) if os.path.isfile(step_p) else 0.0
            lin_def, ang_def = (0.18, 0.35) if step_mb > 10.0 else ((0.12, 0.30) if step_mb > 2.0 else (0.08, 0.25))
            parts = []
            try:
              from OCP.STEPCAFControl import STEPCAFControl_Reader
              from OCP.TDocStd import TDocStd_Document
              from OCP.TCollection import TCollection_ExtendedString
              from OCP.XCAFApp import XCAFApp_Application
              from OCP.XCAFDoc import XCAFDoc_DocumentTool, XCAFDoc_ColorGen, XCAFDoc_ColorSurf, XCAFDoc_ColorCurv
              from OCP.TDF import TDF_LabelSequence
              from OCP.Quantity import Quantity_Color
              from OCP.TopExp import TopExp_Explorer
              from OCP.TopAbs import TopAbs_SOLID, TopAbs_FACE
              from OCP.IFSelect import IFSelect_RetDone
              from OCP.BRepMesh import BRepMesh_IncrementalMesh
              from OCP.StlAPI import StlAPI_Writer

              app = XCAFApp_Application.GetApplication_s()
              doc = TDocStd_Document(TCollection_ExtendedString("MDTV-XCAF"))
              app.NewDocument(TCollection_ExtendedString("MDTV-XCAF"), doc)
              reader = STEPCAFControl_Reader()
              reader.SetColorMode(True)
              reader.SetNameMode(True)
              if reader.ReadFile(step_p) == IFSelect_RetDone and reader.Transfer(doc):
                st = XCAFDoc_DocumentTool.ShapeTool_s(doc.Main())
                ct = XCAFDoc_DocumentTool.ColorTool_s(doc.Main())
                fl = TDF_LabelSequence()
                st.GetFreeShapes(fl)
                writer = StlAPI_Writer()
                if hasattr(writer, "ASCIIMode"):
                  writer.ASCIIMode = False
                elif hasattr(writer, "SetASCIIMode"):
                  writer.SetASCIIMode(False)

                def _col_rgb(shp):
                  q = Quantity_Color()
                  for ct_e in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen, XCAFDoc_ColorCurv):
                    if ct.GetColor(shp, ct_e, q):
                      return [max(0, min(255, int(round(q.Red() * 255.0)))), max(0, min(255, int(round(q.Green() * 255.0)))), max(0, min(255, int(round(q.Blue() * 255.0))))]
                  fe = TopExp_Explorer(shp, TopAbs_FACE)
                  if fe.More():
                    for ct_e in (XCAFDoc_ColorSurf, XCAFDoc_ColorGen):
                      if ct.GetColor(fe.Current(), ct_e, q):
                        return [max(0, min(255, int(round(q.Red() * 255.0)))), max(0, min(255, int(round(q.Green() * 255.0)))), max(0, min(255, int(round(q.Blue() * 255.0))))]
                  return None

                s_idx = 0
                for fi in range(1, fl.Length() + 1):
                  rshp = st.GetShape_s(fl.Value(fi))
                  exp = TopExp_Explorer(rshp, TopAbs_SOLID)
                  while exp.More() and s_idx < 64:
                    sobj = exp.Current()
                    try:
                      BRepMesh_IncrementalMesh(sobj, lin_def, False, ang_def, True)
                    except TypeError:
                      BRepMesh_IncrementalMesh(sobj, lin_def, False, ang_def)
                    out_stl = f"{{prefix}}_solid_{{s_idx}}.stl"
                    if writer.Write(sobj, out_stl) and os.path.isfile(out_stl) and os.path.getsize(out_stl) > 84:
                      rgb = _col_rgb(sobj)
                      if rgb is None:
                        rgb = _col_rgb(rshp)
                      parts.append({{
                          "index": s_idx,
                          "name": f"{{stem_label}}_Part_{{s_idx + 1}}",
                          "path": out_stl,
                          "rgb": rgb,
                          "color_source": "step_xcaf" if rgb is not None else "none",
                      }})
                    s_idx += 1
                    exp.Next()
            except Exception:
              parts = []
            if parts:
              with open(manifest_p, "w", encoding="utf-8") as mf:
                json.dump(parts, mf)
            """)
        pathlib.Path(conv_script).write_text(conv_src, encoding="utf-8")
        self.run_cmd_checked(
            [ocp_py, conv_script],
            tool_name="blender_studio_render",
            timeout_s=timeout_s,
            stage="step_xcaf_parts_ocp",
        )
        if os.path.isfile(manifest_path):
          try:
            loaded = json.loads(
                pathlib.Path(manifest_path).read_text(encoding="utf-8")
            )
            if isinstance(loaded, list):
              extracted_parts = [
                  dict(it) for it in loaded if isinstance(it, Mapping)
              ]
          except ValueError:
            extracted_parts = []

    ascii_colors = extract_step_solid_colors(step_abs, ocp_python="")
    if not extracted_parts:
      tess = self._convert_step_to_stl_for_blender(
          step_abs, timeout_s=timeout_s
      )
      if not tess:
        return []
      first_rgb = None
      first_src = "none"
      for ac in ascii_colors:
        norm = _normalize_rgb_triplet(ac.get("rgb"))
        if norm is not None:
          first_rgb = list(norm)
          first_src = str(ac.get("source") or "step_ascii")
          break
      extracted_parts = [{
          "index": 0,
          "name": str(base_spec.get("name") or stem or "Part_1"),
          "path": tess,
          "rgb": first_rgb,
          "color_source": first_src,
      }]

    specs_out: list[dict[str, Any]] = []
    n_parts = len(extracted_parts)
    for idx, p_info in enumerate(extracted_parts):
      sp = dict(base_spec)
      sp["original_step_path"] = step_abs
      sp["path"] = str(p_info["path"])
      if n_parts > 1:
        base_nm = str(base_spec.get("name") or stem or "Part")
        sp["name"] = str(p_info.get("name") or f"{base_nm}_{idx + 1}")
      else:
        sp.setdefault("name", str(p_info.get("name") or stem or "Part_1"))
      if not caller_has_color:
        rgb = _normalize_rgb_triplet(p_info.get("rgb"))
        c_src = str(p_info.get("color_source") or "none")
        if rgb is None and idx < len(ascii_colors):
          rgb = _normalize_rgb_triplet(ascii_colors[idx].get("rgb"))
          if rgb is not None:
            c_src = str(ascii_colors[idx].get("source") or "step_ascii")
        if rgb is not None:
          sp["color"] = [
              round(rgb[0] / 255.0, 4),
              round(rgb[1] / 255.0, 4),
              round(rgb[2] / 255.0, 4),
              1.0,
          ]
          sp["color_source"] = c_src
        elif n_parts > 1:
          pal = _DISTINCT_PART_PALETTE_RGB[
              idx % len(_DISTINCT_PART_PALETTE_RGB)
          ]
          sp["color"] = [
              round(pal[0] / 255.0, 4),
              round(pal[1] / 255.0, 4),
              round(pal[2] / 255.0, 4),
              1.0,
          ]
          sp["color_source"] = "palette_fallback"
      specs_out.append(sp)
    return specs_out

  def blender_studio_render(
      self,
      mode: str = "studio_hero",
      input_files_json: str = "",
      python_code: str = "",
      output_png_name: str = "studio_render.png",
      samples: int | None = None,
      resolution_x: int | None = None,
      resolution_y: int | None = None,
      explode_distance_mm: float = 28.0,
      screen_texture_png: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      angles: list[Any] | str | None = None,
      views_json: str = "",
      draft: bool = False,
      preserve_step_colors: bool = True,
      output_format: str = "png",
      keyframe_transforms: Sequence[Mapping[str, Any]] | str | None = None,
      animation_frames: int = 24,
      fps: int = 12,
      background_color: str = "",
      script_path: str = "",
      working_dir: str = "",
      blend_file: str = "",
      save_blend_path: str = "",
      render: bool = True,
      export_path: str = "",
      engine: str = "",
      device: str = "",
      timeout_s: float | None = None,
      **kwargs: Any,
  ) -> dict[str, Any]:
    """Runs headless Blender for rendering, `.blend` editing, and 3D export.

    Supports both turnkey multi-part CAD rendering (`mode='studio_hero'`,
    `'exploded'`, or `'cutaway'`) from `.STL`/`.STEP`/`.OBJ`/`.GLB` files and
    full custom Blender `bpy` scripts with pre-loaded PBR material & studio
    lighting helpers (`make_satin_plastic`, `make_frosted_translucent_pc`,
    `make_metal`, `make_ar_cover_glass_mat`, `make_ips_screen_mat`,
    `make_dual_ray_led_mat`, `make_pcb_mat`, `create_studio_cyclorama`,
    `setup_studio_softbox_rig`, `add_studio_camera`, `import_cad_mesh`). Also
    supports loading an existing `.blend` (`blend_file`), saving with packed
    textures (`save_blend_path`), skipping renders (`render=False`) for fast
    edit/inspect/export turns, and exporting `.glb`/`.gltf`/`.stl`/`.obj`/
    `.fbx`/`.usd` (`export_path`).

    Args:
      mode: `'studio_hero'`, `'exploded'`, `'cutaway'`, or `'custom_script'`.
      input_files_json: JSON list of file paths or part spec dicts (`[{"path":
        "top_bezel.stl", "name": "TopBezel", "material": "satin_plastic",
        "color": [0.95, 0.25, 0.14, 1.0], "explode_offset_mm": [0, 0, 28]}]`),
        or a single `.stl`/`.step` file path. If empty and `python_code` and
        `blend_file` are empty, uses the active session `.STL` or `.STEP` file.
      python_code: Optional custom Blender `bpy` Python script. All studio PBR
        and lighting helpers are pre-populated in globals.
      script_path: Optional path to a workspace `.py` Blender script for custom
        script mode (alternative to inline `python_code`; defaults `working_dir`
        to the script's parent directory and prepends it to `sys.path`).
      working_dir: Optional working directory for Blender subprocess execution
        and relative input/output/import resolution.
      blend_file: Optional existing `.blend` scene path to open instead of a
        blank scene for iterative editing, look-dev, rendering, or exporting.
      save_blend_path: Optional output `.blend` path (relative paths resolve
        against `working_dir` if set, else session scratch; auto-appends
        `.blend`; packs external images with `pack_all()` before saving).
      render: When False, skips rendering PNG/GIF/MP4 output so `bpy` edits,
        scene inspection, `.blend` saves, and `export_path` exports complete
        quickly without paying for Cycles path tracing.
      export_path: Optional output 3D file path (`.glb`, `.gltf`, `.stl`,
        `.obj`, `.fbx`, `.usd`, `.usdc`, or `.usda`) exported after scene setup.
      engine: Optional render engine (`'CYCLES'`, `'EEVEE'`, `'WORKBENCH'`,
        default `'CYCLES'`).
      device: Cycles compute device (`'cpu'`, `'auto'`, or `'gpu'`; default
        `'cpu'`). `'auto'` and `'gpu'` probe OPTIX/CUDA/HIP/ONEAPI/METAL and
        fall back to CPU when no GPU device is available.
      output_png_name: Output PNG filename or absolute path.
      samples: Cycles path-tracing sample count (default 48).
      resolution_x: Render width in pixels (default 1280).
      resolution_y: Render height in pixels (default 960).
      explode_distance_mm: Per-tier Z explosion spacing in mm when
        `mode='exploded'`.
      screen_texture_png: Optional path to an RGB565 / UI screenshot PNG for an
        emissive IPS LCD display plane.
      section_plane: Optional non-destructive Boolean cutaway slice (`'quarter'`
        / `'cutaway'`, `'xz'` / `'y'`, `'yz'` / `'x'`, or `'xy'` / `'z'`).
        Automatically defaults to `'quarter'` when `mode='cutaway'`.
      section_offset_mm: Optional slice offset in mm relative to the imported
        assembly bounding-box center (default `0.0`).
      angles: Optional legacy alias for `views_json` specifying multiple camera
        angles in a single Blender run.
      views_json: Optional JSON list (or comma-separated presets) of camera
        views to batch in ONE Blender process, e.g. `'["iso", "top", "front",
        "side"]'` or `'[{"name": "iso", "az_deg": 45, "el_deg": 25}, {"name":
        "front", "az_deg": 0, "el_deg": 12}]'`. Eliminates repeated Blender
        startup and BVH rebuild overhead and returns `rendered_views` with paths
        + timings.
      draft: When True, runs a fast preview pass (`640x480`, `24` adaptive
        Cycles samples capped at `<= 32`, `3` max bounces, `0.08` adaptive
        threshold) for rapid 2-5s layout/fit verification.

    Returns:
      Dictionary with `output_png_path`, `output_png_paths`, `rendered_views`,
      `viewport_png`, `blend_path`, `input_blend_path`, `exported_model_path`,
      `rendered`, `scene_summary`, `blender_version`, `cycles_device`,
      `cycles_backend`, optional `speedup_tip`, and render telemetry.
    """
    render_enabled = bool(render)
    eff_output_format = str(output_format or "png").strip().lower() or "png"
    if eff_output_format not in ("png", "gif", "mp4"):
      return {
          "status": "error",
          "tool": "blender_studio_render",
          "error": (
              f"Unsupported output_format {output_format!r}; expected 'png',"
              " 'gif', or 'mp4'."
          ),
      }
    raw_engine = str(engine or "").strip().upper()
    engine_aliases = {
        "": "CYCLES",
        "CYCLES": "CYCLES",
        "EEVEE": "EEVEE",
        "BLENDER_EEVEE": "EEVEE",
        "BLENDER_EEVEE_NEXT": "BLENDER_EEVEE_NEXT",
        "WORKBENCH": "BLENDER_WORKBENCH",
        "BLENDER_WORKBENCH": "BLENDER_WORKBENCH",
    }
    if raw_engine not in engine_aliases:
      return {
          "status": "error",
          "tool": "blender_studio_render",
          "error": (
              f"Unsupported engine {engine!r}; expected 'CYCLES', 'EEVEE',"
              " or 'WORKBENCH'."
          ),
      }
    eff_engine = engine_aliases[raw_engine]
    caller_explicit_engine = bool(raw_engine)
    raw_device_in = str(device or "").strip().upper()
    raw_device = raw_device_in or "CPU"
    if raw_device not in ("CPU", "AUTO", "GPU"):
      return {
          "status": "error",
          "tool": "blender_studio_render",
          "error": (
              f"Unsupported device {device!r}; expected 'cpu', 'auto', or"
              " 'gpu'."
          ),
      }
    eff_device = raw_device
    caller_explicit_device = bool(raw_device_in)
    is_animation = eff_output_format in ("gif", "mp4") and render_enabled
    eff_bg_rgb = _parse_background_rgb(
        background_color, default_white=is_animation
    )
    eff_bg_label = str(background_color or "").strip().lower() or (
        "white" if is_animation else "studio"
    )
    eff_fps = max(1, min(60, int(fps or 12)))
    eff_anim_frames = max(2, min(180, int(animation_frames or 24)))

    resolved_in, resolve_err = _resolve_workspace_file_input(
        inline_text=python_code,
        file_path=script_path,
        working_dir=working_dir,
        scratch_dir=self.scratch_dir,
        tool_name="blender_studio_render",
        inline_param_name="python_code",
        file_param_name="script_path",
        allow_empty=True,
    )
    if resolve_err is not None:
      return resolve_err
    assert resolved_in is not None
    python_code = resolved_in.text
    resolved_script_path = resolved_in.source_path
    eff_working_dir = resolved_in.working_dir
    py_path_entries = _build_pythonpath_entries(
        script_path=resolved_script_path,
        working_dir=eff_working_dir,
    )
    exec_env = _merge_pythonpath_env(py_path_entries)
    blender_code_filename = resolved_script_path or "<blender_studio_user_code>"

    base_io_dir = eff_working_dir or self.scratch_dir
    raw_blend_in = str(
        blend_file or kwargs.get("input_blend_path") or ""
    ).strip()
    resolved_blend_file = ""
    if raw_blend_in:
      exp_bi = os.path.expanduser(raw_blend_in)
      cand_bi = (
          exp_bi if os.path.isabs(exp_bi) else os.path.join(base_io_dir, exp_bi)
      )
      if not os.path.isfile(cand_bi) and os.path.isfile(exp_bi):
        cand_bi = os.path.abspath(exp_bi)
      if not os.path.isfile(cand_bi):
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": f"Input .blend file not found: {raw_blend_in!r}",
        }
      resolved_blend_file = os.path.abspath(cand_bi)

    supported_export_exts = (
        ".glb",
        ".gltf",
        ".stl",
        ".obj",
        ".fbx",
        ".usd",
        ".usdc",
        ".usda",
    )
    raw_export_path = str(export_path or "").strip()
    resolved_export_path = ""
    if raw_export_path:
      exp_ep = os.path.expanduser(raw_export_path)
      resolved_export_path = os.path.abspath(
          exp_ep if os.path.isabs(exp_ep) else os.path.join(base_io_dir, exp_ep)
      )
      export_ext = os.path.splitext(resolved_export_path)[1].lower()
      if export_ext not in supported_export_exts:
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": (
                f"Unsupported export_path extension {export_ext!r}; expected"
                f" one of {list(supported_export_exts)}."
            ),
        }

    blender_bin = _discover_blender_binary()
    if not blender_bin and (
        not is_animation or python_code.strip() or bool(resolved_blend_file)
    ):
      return self._unavailable_response(
          "blender_studio_render",
          "blender",
          "Blender (`blender`) is not installed on this host.",
      )

    raw_inputs: list[Any] = []
    kw_files = (
        input_files_json
        or kwargs.get("input_files")
        or kwargs.get("parts")
        or kwargs.get("stl_file_path")
        or kwargs.get("step_file_path")
        or kwargs.get("file_path")
        or kwargs.get("step_path")
        or kwargs.get("stl_path")
        or kwargs.get("model_path")
        or kwargs.get("input_path")
        or ""
    )
    if (
        not output_png_name or output_png_name == "studio_render.png"
    ) and kwargs.get("output_png_path"):
      output_png_name = str(kwargs["output_png_path"])
    if isinstance(kw_files, (list, tuple)):
      raw_inputs = list(kw_files)
    elif isinstance(kw_files, str) and kw_files.strip():
      txt = kw_files.strip()
      if txt.startswith("[") or txt.startswith("{"):
        try:
          parsed_in = json.loads(txt)
          raw_inputs = parsed_in if isinstance(parsed_in, list) else [parsed_in]
        except ValueError:
          raw_inputs = [p.strip() for p in txt.split(",") if p.strip()]
      else:
        raw_inputs = [p.strip() for p in txt.split(",") if p.strip()]

    if not raw_inputs and not python_code.strip() and not resolved_blend_file:
      if self.active_stl_path and os.path.isfile(self.active_stl_path):
        raw_inputs = [self.active_stl_path]
      elif self.active_step_path and os.path.isfile(self.active_step_path):
        raw_inputs = [self.active_step_path]

    normalized_specs: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_inputs):
      spec: dict[str, Any] = (
          dict(item) if isinstance(item, Mapping) else {"path": str(item)}
      )
      raw_p = str(spec.get("path") or spec.get("file") or "").strip()
      if not raw_p:
        continue
      if os.path.isabs(raw_p):
        resolved_p = raw_p
      elif eff_working_dir and os.path.isfile(
          os.path.join(eff_working_dir, raw_p)
      ):
        resolved_p = os.path.join(eff_working_dir, raw_p)
      else:
        resolved_p = os.path.join(self.scratch_dir, raw_p)
      if not os.path.isfile(resolved_p) and os.path.isfile(raw_p):
        resolved_p = os.path.abspath(raw_p)
      if not os.path.isfile(resolved_p):
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": f"Input CAD/mesh file not found: {raw_p!r}",
        }
      ext = os.path.splitext(resolved_p)[1].lower()
      if ext == ".blend":
        if resolved_blend_file and (
            os.path.abspath(resolved_blend_file) != os.path.abspath(resolved_p)
        ):
          return {
              "status": "error",
              "tool": "blender_studio_render",
              "error": (
                  "Multiple .blend inputs provided; pass a single base scene"
                  " via `blend_file`."
              ),
          }
        resolved_blend_file = os.path.abspath(resolved_p)
        if not blender_bin:
          return self._unavailable_response(
              "blender_studio_render",
              "blender",
              "Blender (`blender`) is not installed on this host.",
          )
        continue
      if ext in (".step", ".stp"):
        step_parts = self._convert_step_to_colored_parts_for_blender(
            resolved_p,
            spec,
            preserve_step_colors=bool(preserve_step_colors),
            timeout_s=timeout_s,
        )
        if not step_parts:
          return {
              "status": "error",
              "tool": "blender_studio_render",
              "error": (
                  f"Failed to tessellate STEP file {resolved_p!r} to STL for"
                  " Blender."
              ),
          }
        normalized_specs.extend(step_parts)
        continue
      spec["path"] = resolved_p
      spec.setdefault(
          "name",
          os.path.splitext(
              os.path.basename(spec.get("original_step_path") or resolved_p)
          )[0]
          or f"Part_{idx + 1}",
      )
      normalized_specs.append(spec)

    if (
        not normalized_specs
        and not python_code.strip()
        and not resolved_blend_file
    ):
      return {
          "status": "error",
          "tool": "blender_studio_render",
          "error": (
              "Provide `input_files_json` (`.stl`/`.step`/`.glb`),"
              " `blend_file`, or `python_code` (or run a CAD tool first to"
              " populate the active session model)."
          ),
      }

    resolved_screen_png = ""
    if screen_texture_png.strip():
      cand_scr = (
          screen_texture_png.strip()
          if os.path.isabs(screen_texture_png.strip())
          else os.path.join(self.scratch_dir, screen_texture_png.strip())
      )
      if os.path.isfile(cand_scr):
        resolved_screen_png = os.path.abspath(cand_scr)
      elif os.path.isfile(screen_texture_png.strip()):
        resolved_screen_png = os.path.abspath(screen_texture_png.strip())

    raw_out_name = (
        os.path.expanduser(str(output_png_name or "studio_render.png").strip())
        or "studio_render.png"
    )
    if os.path.isabs(raw_out_name):
      raw_out_abs = os.path.abspath(raw_out_name)
    else:
      raw_out_abs = os.path.abspath(
          os.path.join(self.scratch_dir, raw_out_name)
      )
    out_stem_abs = os.path.splitext(raw_out_abs)[0]
    out_png = (
        raw_out_abs
        if raw_out_abs.lower().endswith(".png")
        else f"{out_stem_abs}.png"
    )
    os.makedirs(os.path.dirname(out_png), exist_ok=True)
    stem = os.path.splitext(os.path.basename(out_png))[0] or "studio_render"
    call_uid = uuid.uuid4().hex[:10]

    anim_schedule: list[dict[str, Any]] = []
    if is_animation:
      try:
        anim_schedule = _build_animation_frame_schedule(
            keyframe_transforms,
            [
                str(sp.get("name") or f"Part_{i + 1}")
                for i, sp in enumerate(normalized_specs)
            ],
            animation_frames=eff_anim_frames,
            mode=(mode or "studio_hero").strip().lower(),
            explode_distance_mm=float(explode_distance_mm or 28.0),
        )
      except ValueError as exc:
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": f"Invalid keyframe_transforms: {exc}",
        }

    # Zero-sudo Linux fallback: when Blender isn't installed and caller asked
    # for animated GIF/MP4 output, render frames via fast NumPy/Pillow Z-buffer.
    if not blender_bin and is_animation:
      part_meshes: list[dict[str, Any]] = []
      all_pts_min = [1e30, 1e30, 1e30]
      all_pts_max = [-1e30, -1e30, -1e30]
      for idx, sp in enumerate(normalized_specs):
        p_path = str(sp.get("path") or "")
        if not p_path.lower().endswith(".stl"):
          return {
              "status": "error",
              "tool": "blender_studio_render",
              "error": (
                  "Blender is not installed; NumPy/Pillow animation fallback"
                  " supports `.stl`/`.step` inputs, not"
                  f" {os.path.basename(p_path)!r}."
              ),
          }
        p_tris, _ = parse_stl_triangles_and_metrology(p_path)
        if not p_tris:
          continue
        # Compute per-part centroid pivot and global bounds.
        p_min = [1e30, 1e30, 1e30]
        p_max = [-1e30, -1e30, -1e30]
        for tri in p_tris:
          for vx, vy, vz in tri:
            if vx < p_min[0]:
              p_min[0] = vx
            if vy < p_min[1]:
              p_min[1] = vy
            if vz < p_min[2]:
              p_min[2] = vz
            if vx > p_max[0]:
              p_max[0] = vx
            if vy > p_max[1]:
              p_max[1] = vy
            if vz > p_max[2]:
              p_max[2] = vz
        for axis_i in range(3):
          all_pts_min[axis_i] = min(all_pts_min[axis_i], p_min[axis_i])
          all_pts_max[axis_i] = max(all_pts_max[axis_i], p_max[axis_i])
        part_rgb = _normalize_rgb_triplet(sp.get("color")) or (
            _DISTINCT_PART_PALETTE_RGB[idx % len(_DISTINCT_PART_PALETTE_RGB)]
            if len(normalized_specs) > 1
            else (78, 134, 198)
        )
        part_meshes.append({
            "name": str(sp.get("name") or f"Part_{idx + 1}"),
            "tris": p_tris,
            "pivot": (
                0.5 * (p_min[0] + p_max[0]),
                0.5 * (p_min[1] + p_max[1]),
                0.5 * (p_min[2] + p_max[2]),
            ),
            "rgb": part_rgb,
        })
      if not part_meshes:
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": "No valid mesh triangles found for animation rendering.",
        }
      # Expand framing span to cover keyframe translations without jitter.
      max_shift = 0.0
      for f_spec in anim_schedule:
        for tf in f_spec.get("part_transforms", {}).values():
          tr = tf.get("translate_mm") or [0.0, 0.0, 0.0]
          max_shift = max(
              max_shift,
              math.sqrt(tr[0] ** 2 + tr[1] ** 2 + tr[2] ** 2),
          )
      fixed_center = (
          0.5 * (all_pts_min[0] + all_pts_max[0]),
          0.5 * (all_pts_min[1] + all_pts_max[1]),
          0.5 * (all_pts_min[2] + all_pts_max[2]),
      )
      diag_mm = math.sqrt(
          (all_pts_max[0] - all_pts_min[0]) ** 2
          + (all_pts_max[1] - all_pts_min[1]) ** 2
          + (all_pts_max[2] - all_pts_min[2]) ** 2
      )
      fixed_span = max(1e-3, diag_mm + 2.0 * max_shift)
      fb_w = max(128, min(int(resolution_x or 640), 960 if not draft else 640))
      fb_h = max(96, min(int(resolution_y or 480), 720 if not draft else 480))
      fb_bg = eff_bg_rgb if eff_bg_rgb is not None else (255, 255, 255)
      frames_dir = tempfile.mkdtemp(
          prefix=f"_anim_frames_{call_uid}_", dir=self.scratch_dir
      )
      frame_paths: list[str] = []
      try:
        for f_spec in anim_schedule:
          f_idx = int(f_spec["frame_index"])
          pt_map = f_spec.get("part_transforms") or {}
          frame_tris = []
          frame_cols: list[tuple[int, int, int]] = []
          for pm in part_meshes:
            tf = pt_map.get(pm["name"]) or pt_map.get("*")
            if tf:
              cur_tris = _transform_triangles_3d(
                  pm["tris"],
                  translate_mm=tf.get("translate_mm") or (0.0, 0.0, 0.0),
                  rotate_deg=tf.get("rotate_deg") or (0.0, 0.0, 0.0),
                  pivot_mm=pm["pivot"],
              )
            else:
              cur_tris = pm["tris"]
            frame_tris.extend(cur_tris)
            frame_cols.extend([pm["rgb"]] * len(cur_tris))
          f_png = os.path.join(frames_dir, f"frame_{f_idx:04d}.png")
          render_single_view_triangles_png(
              frame_tris,
              f_png,
              width=fb_w,
              height=fb_h,
              azimuth_deg=float(f_spec.get("camera_azimuth_deg", 38.0)),
              elevation_deg=float(f_spec.get("camera_elevation_deg", 28.0)),
              colors_per_tri=frame_cols,
              background_rgb=fb_bg,
              fixed_center_mm=fixed_center,
              fixed_span_mm=fixed_span,
          )
          frame_paths.append(f_png)
        if frame_paths and os.path.isfile(frame_paths[0]):
          shutil.copyfile(frame_paths[0], out_png)
        pil_py = self._find_python_with_module("PIL")
        anim_res = _assemble_animation_from_frames(
            frame_paths,
            f"{out_stem_abs}.{eff_output_format}",
            output_format=eff_output_format,
            fps=eff_fps,
            fallback_python=pil_py,
        )
      finally:
        shutil.rmtree(frames_dir, ignore_errors=True)
      if not anim_res.get("ok"):
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": str(anim_res.get("error") or "Animation assembly failed."),
            "warnings": anim_res.get("warnings", []),
        }
      fb_warnings = [
          (
              "Blender is not installed on this host; rendered animation via"
              " fast zero-sudo NumPy/Pillow Z-buffer rasterizer fallback."
          ),
          *list(anim_res.get("warnings") or []),
      ]
      raw_save_blend_fb = str(
          save_blend_path or kwargs.get("blend_path") or ""
      ).strip()
      if raw_save_blend_fb:
        fb_warnings.append(
            "Skipped `.blend` export because Blender is not installed on this"
            " host."
        )
      if resolved_export_path:
        fb_warnings.append(
            "Skipped `export_path` export because Blender is not installed on"
            " this host."
        )
      anim_path = str(anim_res["animation_path"])
      fb_artifacts = _collect_export_artifacts([
          (anim_path, f"animation_{anim_res['output_format']}"),
          (out_png, "keyframe_png"),
      ])
      self.active_render_png_path = out_png
      self.jobs_completed += 1
      return {
          "status": "ok",
          "kernel": "numpy_pillow_rasterizer_fallback",
          "mode": (mode or "studio_hero").strip().lower(),
          "output_format": anim_res["output_format"],
          "requested_output_format": eff_output_format,
          "animation_path": anim_path,
          "output_gif_path": anim_res.get("output_gif_path", ""),
          "output_mp4_path": anim_res.get("output_mp4_path", ""),
          "output_png_path": out_png,
          "output_png_paths": [out_png],
          "png_paths": [out_png],
          "viewport_png": out_png,
          "render_png": out_png,
          "blend_path": "",
          "input_blend_path": "",
          "exported_model_path": "",
          "rendered": True,
          "frame_count": int(anim_res["frame_count"]),
          "fps": int(anim_res["fps"]),
          "background_color": eff_bg_label,
          "background_rgb": list(fb_bg),
          "preserve_step_colors": bool(preserve_step_colors),
          "render_size_bytes": os.path.getsize(anim_path),
          "warnings": fb_warnings,
          "export_artifacts": fb_artifacts,
      }

    raw_save_blend = str(
        save_blend_path or kwargs.get("blend_path") or ""
    ).strip()
    if raw_save_blend:
      exp_sb = os.path.expanduser(raw_save_blend)
      is_dir_hint = raw_save_blend.endswith(("/", "\\"))
      cand_sb = os.path.abspath(
          exp_sb if os.path.isabs(exp_sb) else os.path.join(base_io_dir, exp_sb)
      )
      if is_dir_hint or os.path.isdir(cand_sb):
        blend_out = os.path.join(cand_sb, f"{stem}.blend")
      else:
        blend_out = (
            cand_sb
            if cand_sb.lower().endswith(".blend")
            else f"{cand_sb}.blend"
        )
      os.makedirs(os.path.dirname(blend_out), exist_ok=True)
    else:
      blend_out = os.path.join(self.scratch_dir, f"{stem}.blend")
    if resolved_export_path:
      os.makedirs(os.path.dirname(resolved_export_path), exist_ok=True)
    summary_json_path = os.path.join(
        self.scratch_dir, f"_{stem}_blender_summary_{call_uid}.json"
    )
    driver_py_path = os.path.join(
        self.scratch_dir, f"_{stem}_blender_driver_{call_uid}.py"
    )
    if is_animation:
      anim_frames_dir = tempfile.mkdtemp(
          prefix=f"_anim_frames_{call_uid}_", dir=self.scratch_dir
      )
    else:
      anim_frames_dir = ""

    ocp_py_for_driver = ""
    gmsh_bin_for_driver = ""
    if python_code.strip():
      ocp_py_for_driver = (
          self._find_python_with_module("OCP")
          or self._find_python_with_module("build123d")
          or self._find_python_with_module("cadquery")
          or ""
      )
      gmsh_bin_for_driver = _discover_gmsh_binary() or ""

    is_draft = bool(draft)
    caller_explicit_samples = samples is not None
    caller_explicit_rx = resolution_x is not None
    caller_explicit_ry = resolution_y is not None
    if is_draft:
      eff_samples = max(4, min(int(samples), 32)) if samples is not None else 24
      eff_rx = (
          max(128, min(int(resolution_x), 800))
          if resolution_x is not None
          else 640
      )
      eff_ry = (
          max(128, min(int(resolution_y), 600))
          if resolution_y is not None
          else 480
      )
    else:
      eff_samples = max(4, int(samples) if samples is not None else 48)
      eff_rx = max(128, int(resolution_x) if resolution_x is not None else 1280)
      eff_ry = max(128, int(resolution_y) if resolution_y is not None else 960)
    eff_mode = (mode or "studio_hero").strip().lower()
    eff_explode_mm = float(explode_distance_mm or 28.0)
    eff_section_plane = str(section_plane or "").strip().lower()
    if eff_mode == "cutaway" and not eff_section_plane:
      eff_section_plane = "quarter"
    eff_section_offset_m = float(section_offset_mm or 0.0) * 0.001
    eff_step_tess_timeout_s = _resolve_tool_watchdog(
        timeout_s, DEFAULT_TOOL_WATCHDOG_S
    )
    eff_render_timeout_s = _resolve_tool_watchdog(
        timeout_s, DEFAULT_TOOL_WATCHDOG_S
    )

    _ANGLE_PRESETS = {
        "hero": (38.0, 28.0, 1.0),
        "iso": (38.0, 28.0, 1.0),
        "three_quarter": (38.0, 28.0, 1.0),
        "front": (0.0, 12.0, 1.0),
        "back": (180.0, 12.0, 1.0),
        "rear": (180.0, 12.0, 1.0),
        "left": (-90.0, 12.0, 1.0),
        "right": (90.0, 12.0, 1.0),
        "side": (90.0, 12.0, 1.0),
        "top": (0.0, 82.0, 1.05),
        "bottom": (0.0, -82.0, 1.05),
        "iso_front_right": (38.0, 28.0, 1.0),
        "iso_front_left": (-38.0, 28.0, 1.0),
        "iso_back_right": (142.0, 28.0, 1.0),
        "iso_back_left": (-142.0, 28.0, 1.0),
        "back_iso": (-142.0, 28.0, 1.0),
    }
    has_views_json = (
        isinstance(views_json, (list, tuple)) and bool(views_json)
    ) or (isinstance(views_json, str) and bool(views_json.strip()))
    if has_views_json:
      raw_views_source: Any = views_json
    elif kwargs.get("views") is not None:
      raw_views_source = kwargs.get("views")
    elif angles is not None:
      raw_views_source = angles
    else:
      raw_views_source = kwargs.get("angles")
    parsed_angle_items: list[Any] = []
    if isinstance(raw_views_source, str) and raw_views_source.strip():
      a_txt = raw_views_source.strip()
      if a_txt.startswith("[") or a_txt.startswith("{"):
        try:
          dec_a = json.loads(a_txt)
          parsed_angle_items = dec_a if isinstance(dec_a, list) else [dec_a]
        except ValueError as exc:
          if isinstance(views_json, str) and views_json.strip():
            return {
                "status": "error",
                "tool": "blender_studio_render",
                "error": f"Invalid views_json: {exc}",
            }
          parsed_angle_items = [
              t.strip() for t in a_txt.split(",") if t.strip()
          ]
      else:
        parsed_angle_items = [t.strip() for t in a_txt.split(",") if t.strip()]
    elif isinstance(raw_views_source, (list, tuple)):
      parsed_angle_items = list(raw_views_source)

    normalized_angles: list[dict[str, Any]] = []
    seen_view_labels: set[str] = set()
    out_dir = os.path.dirname(out_png)

    def _unique_view_label(raw_label: str, idx: int) -> str:
      base_lbl = (
          re.sub(r"[^a-zA-Z0-9_]+", "_", raw_label).strip("_")
          or f"view_{idx + 1}"
      )
      lbl = base_lbl
      if lbl in seen_view_labels:
        lbl = f"{base_lbl}_{idx + 1}"
      seen_view_labels.add(lbl)
      return lbl

    for a_idx, a_spec in enumerate(parsed_angle_items):
      if isinstance(a_spec, str):
        preset_key = a_spec.strip().lower()
        az, el, dscale = _ANGLE_PRESETS.get(
            preset_key, (38.0 + a_idx * 45.0, 28.0, 1.0)
        )
        safe_lbl = _unique_view_label(preset_key, a_idx)
        normalized_angles.append({
            "name": safe_lbl,
            "azimuth_deg": az,
            "elevation_deg": el,
            "distance_scale": dscale,
            "lens_mm": None,
            "location": None,
            "aim_at": None,
            "output_path": os.path.join(out_dir, f"{stem}_{safe_lbl}.png"),
        })
      elif isinstance(a_spec, (list, tuple)) and len(a_spec) >= 2:
        az = float(a_spec[0])
        el = float(a_spec[1])
        dscale = float(a_spec[2]) if len(a_spec) >= 3 else 1.0
        safe_lbl = _unique_view_label(
            f"az{int(round(az))}_el{int(round(el))}", a_idx
        )
        normalized_angles.append({
            "name": safe_lbl,
            "azimuth_deg": az,
            "elevation_deg": el,
            "distance_scale": dscale,
            "lens_mm": None,
            "location": None,
            "aim_at": None,
            "output_path": os.path.join(out_dir, f"{stem}_{safe_lbl}.png"),
        })
      elif isinstance(a_spec, Mapping):
        preset_key = (
            str(a_spec.get("preset") or a_spec.get("name") or "")
            .strip()
            .lower()
        )
        def_az, def_el, def_ds = _ANGLE_PRESETS.get(
            preset_key, (38.0, 28.0, 1.0)
        )
        raw_az = next(
            (
                a_spec[k]
                for k in ("azimuth_deg", "az_deg", "azimuth", "az")
                if a_spec.get(k) is not None
            ),
            def_az,
        )
        raw_el = next(
            (
                a_spec[k]
                for k in ("elevation_deg", "el_deg", "elevation", "el")
                if a_spec.get(k) is not None
            ),
            def_el,
        )
        az = float(raw_az)
        el = float(raw_el)
        dscale = float(
            a_spec.get(
                "distance_scale",
                a_spec.get("dist_scale", def_ds),
            )
        )
        raw_lens = (
            a_spec.get("lens_mm")
            if a_spec.get("lens_mm") is not None
            else a_spec.get("focal_length_mm")
        )
        lens_v = float(raw_lens) if raw_lens is not None else None
        raw_loc = a_spec.get("location")
        loc_v = (
            [float(c) for c in raw_loc[:3]]
            if isinstance(raw_loc, (list, tuple)) and len(raw_loc) >= 3
            else None
        )
        raw_aim = a_spec.get("aim_at", a_spec.get("target"))
        aim_v = (
            [float(c) for c in raw_aim[:3]]
            if isinstance(raw_aim, (list, tuple)) and len(raw_aim) >= 3
            else None
        )
        raw_lbl = str(a_spec.get("name") or preset_key or f"view_{a_idx + 1}")
        safe_lbl = _unique_view_label(raw_lbl, a_idx)
        raw_view_out = str(
            a_spec.get("output_path") or a_spec.get("output_png_name") or ""
        ).strip()
        if raw_view_out:
          exp_vo = os.path.expanduser(raw_view_out)
          view_out_p = os.path.abspath(
              exp_vo if os.path.isabs(exp_vo) else os.path.join(out_dir, exp_vo)
          )
        else:
          view_out_p = os.path.join(out_dir, f"{stem}_{safe_lbl}.png")
        normalized_angles.append({
            "name": safe_lbl,
            "azimuth_deg": az,
            "elevation_deg": el,
            "distance_scale": dscale,
            "lens_mm": lens_v,
            "location": loc_v,
            "aim_at": aim_v,
            "output_path": view_out_p,
        })

    total_render_frames = max(
        1,
        len(anim_schedule)
        if is_animation
        else (len(normalized_angles) if normalized_angles else 1),
    )
    if eff_render_timeout_s > 60.0:
      cycles_time_limit_s = round(
          max(2.0, (eff_render_timeout_s - 45.0) / total_render_frames), 2
      )
    else:
      cycles_time_limit_s = round(
          max(1.0, (eff_render_timeout_s * 0.75) / total_render_frames), 2
      )

    driver_src = textwrap.dedent(f"""\
        import ast
        import hashlib
        import json
        import math
        import os
        import shutil
        import subprocess
        import sys
        import time
        import warnings
        import bpy
        import bmesh
        from mathutils import Euler, Vector

        warnings.filterwarnings(
            "ignore",
            message=r".*use_nodes.*",
            category=DeprecationWarning,
        )

        work_dir = {self.scratch_dir!r}
        output_png_path = {out_png!r}
        blend_out_path = {blend_out!r}
        input_blend_path = {resolved_blend_file!r}
        render_enabled = {render_enabled!r}
        export_model_path = {resolved_export_path!r}
        requested_engine = {eff_engine!r}
        caller_explicit_engine = {caller_explicit_engine!r}
        requested_device = {eff_device!r}
        caller_explicit_device = {caller_explicit_device!r}
        caller_explicit_rx = {caller_explicit_rx!r}
        caller_explicit_ry = {caller_explicit_ry!r}
        summary_json_path = {summary_json_path!r}
        input_specs = {normalized_specs!r}
        render_angles = {normalized_angles!r}
        render_views = render_angles
        screen_texture_png = {resolved_screen_png!r}
        render_mode = {eff_mode!r}
        draft_mode = {is_draft!r}
        samples = {eff_samples!r}
        caller_explicit_samples = {caller_explicit_samples!r}
        _effective_explicit_samples = bool(caller_explicit_samples)
        _effective_explicit_adaptive_threshold = False
        _cpu_no_denoiser_optimized = False
        resolution_x = {eff_rx!r}
        resolution_y = {eff_ry!r}
        explode_distance_mm = {eff_explode_mm!r}
        section_plane = {eff_section_plane!r}
        section_offset_m = {eff_section_offset_m!r}
        ocp_python_bin = {ocp_py_for_driver!r}
        gmsh_binary = {gmsh_bin_for_driver!r}
        step_tess_timeout_s = {eff_step_tess_timeout_s!r}
        cycles_time_limit_s = {cycles_time_limit_s!r}
        background_rgb_255 = {list(eff_bg_rgb) if eff_bg_rgb is not None else None!r}
        anim_schedule = {anim_schedule!r}
        anim_frames_dir = {anim_frames_dir!r}
        rendered_anim_frames_out = []

        def _set_use_nodes_compat(target, val=True):
          if target is None:
            return val
          if not val:
            try:
              target.use_nodes = False
            except Exception:
              pass
            return val
          if getattr(target, "node_tree", None) is None or bpy.app.version < (5, 0, 0):
            try:
              target.use_nodes = True
            except Exception:
              pass
          return val

        def _available_cycles_denoisers(cycles_obj=None):
          target = cycles_obj if cycles_obj is not None else getattr(bpy.types, "CyclesRenderSettings", None)
          try:
            prop = target.bl_rna.properties.get("denoiser") if target is not None else None
            if prop is not None:
              return tuple(prop.enum_items.keys())
          except Exception:
            pass
          return ()

        def _safe_set_cycles_denoiser(cycles_obj, desired="OPENIMAGEDENOISE"):
          if cycles_obj is None:
            return ""
          if not hasattr(cycles_obj, "bl_rna") or "denoiser" not in getattr(getattr(cycles_obj, "bl_rna", None), "properties", {{}}):
            try:
              cycles_obj.denoiser = desired
              return desired
            except Exception:
              return ""
          avail = _available_cycles_denoisers(cycles_obj)
          req = str(desired or "").strip()
          chosen = ""
          if req and req in avail:
            chosen = req
          elif "OPENIMAGEDENOISE" in avail:
            chosen = "OPENIMAGEDENOISE"
          elif "OPTIX" in avail:
            chosen = "OPTIX"
          elif avail:
            chosen = avail[0]
          if chosen:
            try:
              if hasattr(cycles_obj, "use_denoising"):
                cycles_obj.use_denoising = True
              cycles_obj.denoiser = chosen
              return chosen
            except Exception:
              pass
          if hasattr(cycles_obj, "use_denoising"):
            try:
              cycles_obj.use_denoising = False
            except Exception:
              pass
          return ""

        def _optimize_cpu_cycles_without_denoiser(
            scn,
            *,
            explicit_samples=False,
            explicit_adaptive_threshold=False,
        ):
          global _cpu_no_denoiser_optimized
          if scn is None or getattr(scn.render, "engine", "") != "CYCLES":
            return False
          cycles_obj = getattr(scn, "cycles", None)
          if cycles_obj is None:
            return False
          device = str(getattr(cycles_obj, "device", "CPU") or "CPU").upper()
          avail_denoisers = _available_cycles_denoisers(cycles_obj)
          has_denoiser = bool(
              avail_denoisers and getattr(cycles_obj, "use_denoising", False)
          )
          if device != "CPU" or has_denoiser:
            return False
          if not avail_denoisers and hasattr(cycles_obj, "use_denoising"):
            try:
              cycles_obj.use_denoising = False
            except Exception:
              pass
          cur_samples = int(getattr(cycles_obj, "samples", 48) or 48)
          cap_samples = int(samples) if (caller_explicit_samples or draft_mode) else 64
          if draft_mode:
            if cur_samples > min(32, cap_samples):
              cycles_obj.samples = min(32, cap_samples)
              cur_samples = cycles_obj.samples
          elif not explicit_samples and cur_samples > max(64, cap_samples):
            cycles_obj.samples = cap_samples
            cur_samples = cap_samples
          if hasattr(cycles_obj, "use_adaptive_sampling"):
            cycles_obj.use_adaptive_sampling = True
            cur_thr = float(getattr(cycles_obj, "adaptive_threshold", 0.0) or 0.0)
            target_thr = 0.08 if draft_mode else 0.03
            if cur_thr <= 0.0 or (draft_mode and cur_thr < target_thr) or (not explicit_adaptive_threshold and cur_thr < target_thr):
              cycles_obj.adaptive_threshold = target_thr
          if hasattr(cycles_obj, "adaptive_min_samples"):
            cur_min = int(getattr(cycles_obj, "adaptive_min_samples", 0) or 0)
            max_min = 8 if draft_mode else 16
            target_min = min(max_min, max(4, cur_samples // 4))
            if cur_min <= 0 or cur_min > max_min or cur_min > cur_samples:
              cycles_obj.adaptive_min_samples = target_min
          max_b_lim = 3 if draft_mode else 6
          diff_b_lim = 1 if draft_mode else 2
          gloss_b_lim = 2 if draft_mode else 3
          trans_b_lim = 2 if draft_mode else 4
          if hasattr(cycles_obj, "max_bounces") and int(cycles_obj.max_bounces) > max_b_lim:
            cycles_obj.max_bounces = max_b_lim
          if hasattr(cycles_obj, "diffuse_bounces") and int(cycles_obj.diffuse_bounces) > diff_b_lim:
            cycles_obj.diffuse_bounces = diff_b_lim
          if hasattr(cycles_obj, "glossy_bounces") and int(cycles_obj.glossy_bounces) > gloss_b_lim:
            cycles_obj.glossy_bounces = gloss_b_lim
          if hasattr(cycles_obj, "transmission_bounces") and int(cycles_obj.transmission_bounces) > trans_b_lim:
            cycles_obj.transmission_bounces = trans_b_lim
          if hasattr(cycles_obj, "transparent_max_bounces") and int(cycles_obj.transparent_max_bounces) > trans_b_lim:
            cycles_obj.transparent_max_bounces = trans_b_lim
          if draft_mode:
            if int(getattr(scn.render, "resolution_x", resolution_x)) > resolution_x:
              scn.render.resolution_x = int(resolution_x)
            if int(getattr(scn.render, "resolution_y", resolution_y)) > resolution_y:
              scn.render.resolution_y = int(resolution_y)
          if hasattr(cycles_obj, "volume_bounces") and int(cycles_obj.volume_bounces) > 0:
            cycles_obj.volume_bounces = 0
          if hasattr(cycles_obj, "caustics_reflective"):
            cycles_obj.caustics_reflective = False
          if hasattr(cycles_obj, "caustics_refractive"):
            cycles_obj.caustics_refractive = False
          if hasattr(cycles_obj, "sample_clamp_indirect"):
            cur_clamp = float(getattr(cycles_obj, "sample_clamp_indirect", 0.0) or 0.0)
            if cur_clamp <= 0.0 or cur_clamp > 10.0:
              cycles_obj.sample_clamp_indirect = 10.0
          if hasattr(cycles_obj, "use_light_tree"):
            cycles_obj.use_light_tree = False
          if hasattr(scn.render, "use_persistent_data"):
            try:
              scn.render.use_persistent_data = True
            except Exception:
              pass
          _cpu_no_denoiser_optimized = True
          return True

        def _guarded_blender_render(*args, **kwargs):
          scn_r = bpy.context.scene
          _optimize_cpu_cycles_without_denoiser(
              scn_r,
              explicit_samples=_effective_explicit_samples,
              explicit_adaptive_threshold=_effective_explicit_adaptive_threshold,
          )
          if (
              scn_r is not None
              and getattr(scn_r.render, "engine", "") == "CYCLES"
              and hasattr(scn_r, "cycles")
              and hasattr(scn_r.cycles, "time_limit")
              and float(getattr(scn_r.cycles, "time_limit", 0.0) or 0.0) <= 0.0
              and cycles_time_limit_s > 0.0
          ):
            try:
              scn_r.cycles.time_limit = float(cycles_time_limit_s)
            except Exception:
              pass
          return bpy.ops.render.render(*args, **kwargs)

        def _guarded_blend_render(*args, **kwargs):
          scn_r = bpy.context.scene
          cyc_r = getattr(scn_r, "cycles", None) if scn_r is not None else None
          rnd_r = getattr(scn_r, "render", None) if scn_r is not None else None
          saved_cyc = {{}}
          if cyc_r is not None:
            for attr in (
                "use_denoising",
                "samples",
                "use_adaptive_sampling",
                "adaptive_threshold",
                "adaptive_min_samples",
                "max_bounces",
                "diffuse_bounces",
                "glossy_bounces",
                "transmission_bounces",
                "transparent_max_bounces",
                "volume_bounces",
                "caustics_reflective",
                "caustics_refractive",
                "sample_clamp_indirect",
                "use_light_tree",
                "time_limit",
            ):
              if hasattr(cyc_r, attr):
                saved_cyc[attr] = getattr(cyc_r, attr)
          has_persist = (
              rnd_r is not None and hasattr(rnd_r, "use_persistent_data")
          )
          saved_persist = (
              getattr(rnd_r, "use_persistent_data") if has_persist else None
          )
          try:
            return _guarded_blender_render(*args, **kwargs)
          finally:
            if cyc_r is not None:
              for attr, val in saved_cyc.items():
                try:
                  setattr(cyc_r, attr, val)
                except Exception:
                  pass
            if has_persist and rnd_r is not None:
              try:
                rnd_r.use_persistent_data = saved_persist
              except Exception:
                pass

        class _BlenderCompatAstGuard(ast.NodeTransformer):
          def __init__(self):
            super().__init__()
            self.user_set_samples = False
            self.user_set_adaptive_threshold = False

          def visit_Assign(self, node):
            self.generic_visit(node)
            for tgt in node.targets:
              if isinstance(tgt, ast.Attribute):
                if tgt.attr == "samples":
                  self.user_set_samples = True
                elif tgt.attr == "adaptive_threshold":
                  self.user_set_adaptive_threshold = True
            if len(node.targets) == 1 and isinstance(node.targets[0], ast.Attribute):
              attr_t = node.targets[0]
              if attr_t.attr == "denoiser":
                return ast.copy_location(
                    ast.Expr(
                        value=ast.Call(
                            func=ast.Name(id="_safe_set_cycles_denoiser", ctx=ast.Load()),
                            args=[attr_t.value, node.value],
                            keywords=[],
                        )
                    ),
                    node,
                )
              if attr_t.attr == "use_nodes":
                return ast.copy_location(
                    ast.Expr(
                        value=ast.Call(
                            func=ast.Name(id="_set_use_nodes_compat", ctx=ast.Load()),
                            args=[attr_t.value, node.value],
                            keywords=[],
                        )
                    ),
                    node,
                )
            return node

          def visit_Call(self, node):
            self.generic_visit(node)
            if (
                isinstance(node.func, ast.Name)
                and node.func.id == "configure_cycles_studio"
            ):
              if len(node.args) >= 2 or any(
                  kw.arg == "samples" for kw in node.keywords
              ):
                self.user_set_samples = True
              if len(node.args) >= 7 or any(
                  kw.arg == "adaptive_threshold" for kw in node.keywords
              ):
                self.user_set_adaptive_threshold = True
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "render"
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "render"
            ):
              return ast.copy_location(
                  ast.Call(
                      func=ast.Name(
                          id="_guarded_blend_render" if input_blend_path else "_guarded_blender_render",
                          ctx=ast.Load(),
                      ),
                      args=node.args,
                      keywords=node.keywords,
                  ),
                  node,
              )
            return node

        def set_bsdf_inputs(bsdf, **kwargs):
          socket_aliases = {{
              "base_color": ("Base Color",),
              "roughness": ("Roughness",),
              "metallic": ("Metallic",),
              "ior": ("IOR",),
              "transmission": ("Transmission Weight", "Transmission"),
              "coat": ("Coat Weight", "Clearcoat"),
              "coat_roughness": ("Coat Roughness", "Clearcoat Roughness"),
              "specular": ("Specular IOR Level", "Specular"),
              "anisotropic": ("Anisotropic",),
              "anisotropic_rotation": ("Anisotropic Rotation",),
              "emission_color": ("Emission Color", "Emission"),
              "emission_strength": ("Emission Strength",),
              "alpha": ("Alpha",),
          }}
          for key, val in kwargs.items():
            candidates = socket_aliases.get(key, (key,))
            for sock_name in candidates:
              if sock_name in bsdf.inputs:
                bsdf.inputs[sock_name].default_value = val
                break

        _active_cycles_device = "CPU"
        _active_cycles_backend = "CPU"

        def _resolve_render_engine(scn, desired="CYCLES"):
          req = str(desired or "CYCLES").strip().upper()
          if req == "EEVEE":
            candidates = ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE")
          elif req == "BLENDER_EEVEE_NEXT":
            candidates = ("BLENDER_EEVEE_NEXT", "BLENDER_EEVEE")
          else:
            candidates = (req,)
          for eng in candidates:
            try:
              scn.render.engine = eng
              return eng
            except Exception:
              continue
          scn.render.engine = "CYCLES"
          return "CYCLES"

        def _configure_cycles_device(scn, desired="CPU"):
          global _active_cycles_device, _active_cycles_backend
          req = str(desired or "CPU").strip().upper()
          if req in ("AUTO", "GPU"):
            try:
              addon = bpy.context.preferences.addons.get("cycles")
              cprefs = addon.preferences if addon is not None else None
              if cprefs is not None:
                for backend in ("OPTIX", "CUDA", "HIP", "ONEAPI", "METAL"):
                  try:
                    cprefs.compute_device_type = backend
                    if hasattr(cprefs, "refresh_devices"):
                      cprefs.refresh_devices()
                    else:
                      cprefs.get_devices()
                    devs = list(getattr(cprefs, "devices", ()) or ())
                    gpu_devs = [d for d in devs if getattr(d, "type", "") == backend]
                    if gpu_devs:
                      for d in devs:
                        d.use = getattr(d, "type", "") == backend
                      scn.cycles.device = "GPU"
                      _active_cycles_device = "GPU"
                      _active_cycles_backend = backend
                      return "GPU", backend
                  except Exception:
                    continue
                try:
                  cprefs.compute_device_type = "NONE"
                except Exception:
                  pass
            except Exception:
              pass
          scn.cycles.device = "CPU"
          _active_cycles_device = "CPU"
          _active_cycles_backend = "CPU"
          return "CPU", "CPU"

        def _apply_blend_render_overrides(scene=None):
          scn = scene or bpy.context.scene
          if caller_explicit_engine:
            _resolve_render_engine(scn, requested_engine)
          if scn.render.engine == "CYCLES":
            if caller_explicit_device:
              _configure_cycles_device(scn, requested_device)
            if caller_explicit_samples or draft_mode:
              eff_s = min(int(samples), 32) if draft_mode else int(samples)
              scn.cycles.samples = eff_s
          if caller_explicit_rx or draft_mode:
            scn.render.resolution_x = int(resolution_x)
          if caller_explicit_ry or draft_mode:
            scn.render.resolution_y = int(resolution_y)
          if caller_explicit_rx or caller_explicit_ry or draft_mode:
            scn.render.resolution_percentage = 100
          if render_enabled:
            scn.render.image_settings.file_format = "PNG"
            scn.render.image_settings.color_mode = "RGB"
            scn.render.image_settings.color_depth = "8"

        def configure_cycles_studio(
            scene=None,
            samples=samples,
            res_x=resolution_x,
            res_y=resolution_y,
            exposure=0.0,
            engine="CYCLES",
            adaptive_threshold=0.04,
            device=requested_device,
            preserve_world=False,
        ):
          scn = scene or bpy.context.scene
          _resolve_render_engine(scn, engine)
          if hasattr(scn.render, "use_persistent_data"):
            try:
              scn.render.use_persistent_data = True
            except Exception:
              pass
          if scn.render.engine == "CYCLES":
            _configure_cycles_device(scn, device)
            eff_s = min(int(samples), 32) if draft_mode else int(samples)
            scn.cycles.samples = eff_s
            eff_thr = max(float(adaptive_threshold), 0.08) if draft_mode else float(adaptive_threshold)
            if hasattr(scn.cycles, "use_adaptive_sampling"):
              scn.cycles.use_adaptive_sampling = True
              scn.cycles.adaptive_threshold = eff_thr
            if hasattr(scn.cycles, "adaptive_min_samples"):
              max_min = 8 if draft_mode else 16
              scn.cycles.adaptive_min_samples = min(max_min, max(4, eff_s // 4))
            if hasattr(scn.cycles, "use_light_tree"):
              scn.cycles.use_light_tree = False
            _safe_set_cycles_denoiser(scn.cycles, "OPENIMAGEDENOISE")
            if hasattr(scn.cycles, "denoising_input_passes"):
              try:
                scn.cycles.denoising_input_passes = "RGB_ALBEDO_NORMAL"
              except Exception:
                pass
            scn.cycles.max_bounces = 3 if draft_mode else 6
            scn.cycles.diffuse_bounces = 1 if draft_mode else 2
            scn.cycles.glossy_bounces = 2 if draft_mode else 3
            scn.cycles.transmission_bounces = 2 if draft_mode else 4
            scn.cycles.transparent_max_bounces = 2 if draft_mode else 4
            if hasattr(scn.cycles, "volume_bounces"):
              scn.cycles.volume_bounces = 0
            if hasattr(scn.cycles, "caustics_reflective"):
              scn.cycles.caustics_reflective = False
            if hasattr(scn.cycles, "caustics_refractive"):
              scn.cycles.caustics_refractive = False
            if hasattr(scn.cycles, "sample_clamp_indirect"):
              scn.cycles.sample_clamp_indirect = 10.0
            if (
                hasattr(scn.cycles, "time_limit")
                and float(getattr(scn.cycles, "time_limit", 0.0) or 0.0) <= 0.0
                and cycles_time_limit_s > 0.0
            ):
              try:
                scn.cycles.time_limit = float(cycles_time_limit_s)
              except Exception:
                pass
            _optimize_cpu_cycles_without_denoiser(
                scn,
                explicit_samples=True,
                explicit_adaptive_threshold=True,
            )
          scn.render.resolution_x = int(res_x)
          scn.render.resolution_y = int(res_y)
          scn.render.resolution_percentage = 100
          scn.render.image_settings.file_format = "PNG"
          scn.render.image_settings.color_mode = "RGB"
          scn.render.image_settings.color_depth = "8"
          scn.render.filepath = output_png_path
          if not preserve_world:
            for vt in ("AgX", "Filmic", "Standard"):
              try:
                scn.view_settings.view_transform = vt
                break
              except Exception:
                continue
            if scn.view_settings.view_transform == "AgX":
              for lk in ("AgX - Medium High Contrast", "Medium High Contrast", "None"):
                try:
                  scn.view_settings.look = lk
                  break
                except Exception:
                  continue
            scn.view_settings.exposure = float(exposure)
            scn.view_settings.gamma = 1.0

            world = bpy.data.worlds.get("StudioWorld") or bpy.data.worlds.new("StudioWorld")
            scn.world = world
            _set_use_nodes_compat(world, True)
            bg = world.node_tree.nodes.get("Background") if world.node_tree else None
            if bg:
              bg.inputs["Color"].default_value = (0.14, 0.16, 0.19, 1.0)
              bg.inputs["Strength"].default_value = 0.28
          return scn

        def clear_scene():
          bpy.ops.object.select_all(action="SELECT")
          bpy.ops.object.delete(use_global=False)

        def _apply_auto_smooth(obj, angle_deg=34.0):
          if obj is None or obj.type != "MESH":
            return
          bpy.context.view_layer.objects.active = obj
          obj.select_set(True)
          try:
            mod = obj.modifiers.new("EdgeSplit", "EDGE_SPLIT")
            mod.split_angle = math.radians(angle_deg)
          except Exception:
            pass
          try:
            bpy.ops.object.shade_smooth()
          except Exception:
            pass
          obj.select_set(False)

        def _tessellate_step_for_import(step_filepath):
          abs_step = os.path.abspath(step_filepath)
          if not os.path.isfile(abs_step):
            raise FileNotFoundError(f"STEP file not found: {{step_filepath!r}}")
          step_mtime = os.path.getmtime(abs_step)
          base_no_ext = os.path.splitext(abs_step)[0]
          stem_s = os.path.splitext(os.path.basename(abs_step))[0]
          tag = hashlib.sha256(abs_step.encode("utf-8")).hexdigest()[:10]
          tess_stl = os.path.join(work_dir, f"_{{stem_s}}_{{tag}}_step_tess.stl")
          for cand in (f"{{base_no_ext}}.stl", f"{{base_no_ext}}.STL", tess_stl):
            try:
              if os.path.isfile(cand) and os.path.getsize(cand) > 84 and os.path.getmtime(cand) >= step_mtime:
                return cand
            except OSError:
              continue
          clean_env = dict(os.environ)
          clean_env.pop("PYTHONHOME", None)
          clean_env.pop("PYTHONPATH", None)
          clean_env["PYTHONSAFEPATH"] = "1"
          tess_diagnostics = []
          if ocp_python_bin and os.path.isfile(ocp_python_bin):
            helper_py = os.path.join(work_dir, f"_tess_step_{{tag}}_{call_uid}.py")
            helper_code = (
                "import os\\n"
                f"step_p = {{abs_step!r}}\\n"
                f"stl_p = {{tess_stl!r}}\\n"
                "step_mb = os.path.getsize(step_p) / (1024.0 * 1024.0) if os.path.isfile(step_p) else 0.0\\n"
                "if step_mb > 10.0:\\n"
                "  lin_def, ang_def = 0.18, 0.35\\n"
                "elif step_mb > 2.0:\\n"
                "  lin_def, ang_def = 0.12, 0.30\\n"
                "else:\\n"
                "  lin_def, ang_def = 0.08, 0.25\\n"
                "done = False\\n"
                "try:\\n"
                "  from OCP.STEPControl import STEPControl_Reader\\n"
                "  from OCP.IFSelect import IFSelect_RetDone\\n"
                "  from OCP.BRepMesh import BRepMesh_IncrementalMesh\\n"
                "  from OCP.StlAPI import StlAPI_Writer\\n"
                "  r = STEPControl_Reader()\\n"
                "  if r.ReadFile(step_p) == IFSelect_RetDone:\\n"
                "    r.TransferRoots()\\n"
                "    shp = r.OneShape()\\n"
                "    try:\\n"
                "      BRepMesh_IncrementalMesh(shp, lin_def, False, ang_def, True)\\n"
                "    except TypeError:\\n"
                "      BRepMesh_IncrementalMesh(shp, lin_def, False, ang_def)\\n"
                "    w = StlAPI_Writer()\\n"
                "    if hasattr(w, 'ASCIIMode'): w.ASCIIMode = False\\n"
                "    w.Write(shp, stl_p)\\n"
                "    done = os.path.isfile(stl_p) and os.path.getsize(stl_p) > 84\\n"
                "except Exception:\\n"
                "  pass\\n"
                "if not done:\\n"
                "  try:\\n"
                "    import build123d as bd\\n"
                "    bd.export_stl(bd.import_step(step_p), stl_p, tolerance=lin_def, angular_tolerance=ang_def)\\n"
                "    done = os.path.isfile(stl_p) and os.path.getsize(stl_p) > 84\\n"
                "  except Exception:\\n"
                "    import cadquery as cq\\n"
                "    cq.exporters.export(cq.importers.importStep(step_p), stl_p, exportType='STL', tolerance=lin_def, angularTolerance=ang_def)\\n"
            )
            with open(helper_py, "w", encoding="utf-8") as hfh:
              hfh.write(helper_code)
            try:
              proc_ocp = subprocess.run(
                  [ocp_python_bin, helper_py],
                  stdin=subprocess.DEVNULL,
                  capture_output=True,
                  env=clean_env,
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                  check=False,
                  timeout=step_tess_timeout_s,
              )
              if proc_ocp.returncode != 0:
                tess_diagnostics.append({{
                    "backend": "ocp_python",
                    "timed_out": False,
                    "exit_code": proc_ocp.returncode,
                    "timeout_s": step_tess_timeout_s,
                }})
            except subprocess.TimeoutExpired:
              tess_diagnostics.append({{
                  "backend": "ocp_python",
                  "timed_out": True,
                  "timeout_s": step_tess_timeout_s,
                  "step_filepath": abs_step,
              }})
            if os.path.isfile(tess_stl) and os.path.getsize(tess_stl) > 84:
              return tess_stl
          if gmsh_binary and os.path.isfile(gmsh_binary):
            try:
              proc_gmsh = subprocess.run(
                  [gmsh_binary, abs_step, "-2", "-format", "stl", "-o", tess_stl],
                  stdin=subprocess.DEVNULL,
                  capture_output=True,
                  env=clean_env,
                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                  check=False,
                  timeout=step_tess_timeout_s,
              )
              if proc_gmsh.returncode != 0:
                tess_diagnostics.append({{
                    "backend": "gmsh",
                    "timed_out": False,
                    "exit_code": proc_gmsh.returncode,
                    "timeout_s": step_tess_timeout_s,
                }})
            except subprocess.TimeoutExpired:
              tess_diagnostics.append({{
                  "backend": "gmsh",
                  "timed_out": True,
                  "timeout_s": step_tess_timeout_s,
                  "step_filepath": abs_step,
              }})
            if os.path.isfile(tess_stl) and os.path.getsize(tess_stl) > 84:
              return tess_stl
          timed_out_backends = [d["backend"] for d in tess_diagnostics if d.get("timed_out")]
          if timed_out_backends:
            raise TimeoutError(
                f"STEP-to-STL tessellation for {{step_filepath!r}} timed out after "
                f"{{step_tess_timeout_s}}s in {{', '.join(timed_out_backends)}} "
                f"(diagnostics={{json.dumps(tess_diagnostics)}}). "
                "Pass a larger `timeout_s` or pre-tessellate the STEP file to .stl."
            )
          raise ValueError(
              f"Failed to tessellate STEP file {{step_filepath!r}} to STL for Blender import "
              f"(diagnostics={{json.dumps(tess_diagnostics)}})."
          )

        def import_cad_mesh(
            filepath,
            name=None,
            mat=None,
            parent=None,
            scale=0.001,
            location=(0.0, 0.0, 0.0),
            rotation_euler=(0.0, 0.0, 0.0),
            smooth_angle_deg=34.0,
        ):
          resolved_fp = os.path.expanduser(str(filepath))
          if not os.path.isabs(resolved_fp) and not os.path.isfile(resolved_fp):
            cand_wd = os.path.join(work_dir, resolved_fp)
            if os.path.isfile(cand_wd):
              resolved_fp = cand_wd
          ext = os.path.splitext(resolved_fp)[1].lower()
          if ext in (".step", ".stp"):
            resolved_fp = _tessellate_step_for_import(resolved_fp)
            ext = ".stl"
          before = set(bpy.data.objects)
          if ext == ".stl":
            if hasattr(bpy.ops.wm, "stl_import"):
              bpy.ops.wm.stl_import(filepath=resolved_fp)
            else:
              bpy.ops.import_mesh.stl(filepath=resolved_fp)
          elif ext == ".obj":
            if hasattr(bpy.ops.wm, "obj_import"):
              bpy.ops.wm.obj_import(filepath=resolved_fp)
            else:
              bpy.ops.import_scene.obj(filepath=resolved_fp)
          elif ext == ".ply":
            if hasattr(bpy.ops.wm, "ply_import"):
              bpy.ops.wm.ply_import(filepath=resolved_fp)
            else:
              bpy.ops.import_mesh.ply(filepath=resolved_fp)
          elif ext in (".glb", ".gltf"):
            bpy.ops.import_scene.gltf(filepath=resolved_fp)
          elif ext == ".fbx":
            bpy.ops.import_scene.fbx(filepath=resolved_fp)
          else:
            raise ValueError(f"Unsupported mesh format: {{ext}}")
          imported = [o for o in bpy.data.objects if o not in before and o.type == "MESH"]
          if not imported:
            obj = bpy.context.selected_objects[0]
          elif len(imported) == 1:
            obj = imported[0]
          else:
            bpy.ops.object.select_all(action="DESELECT")
            for o in imported:
              o.select_set(True)
            bpy.context.view_layer.objects.active = imported[0]
            bpy.ops.object.join()
            obj = bpy.context.view_layer.objects.active
          if name:
            obj.name = name
          if scale != 1.0:
            obj.scale = (scale, scale, scale)
            bpy.context.view_layer.objects.active = obj
            obj.select_set(True)
            bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
            obj.select_set(False)
          _apply_auto_smooth(obj, smooth_angle_deg)
          if mat is not None:
            obj.data.materials.clear()
            obj.data.materials.append(mat)
          if parent is not None:
            obj.parent = parent
          obj.location = Vector(location)
          obj.rotation_euler = Euler(rotation_euler, "XYZ")
          return obj

        def _new_material_nodes(name, add_bsdf=True):
          mat = bpy.data.materials.new(name)
          _set_use_nodes_compat(mat, True)
          nodes = mat.node_tree.nodes
          links = mat.node_tree.links
          nodes.clear()
          out = nodes.new("ShaderNodeOutputMaterial")
          bsdf = nodes.new("ShaderNodeBsdfPrincipled") if add_bsdf else None
          return mat, nodes, links, out, bsdf

        def make_satin_plastic(name, base_rgba, roughness=0.28, bump_strength=0.04, noise_scale=650.0, coat=0.08):
          mat, nodes, links, out, bsdf = _new_material_nodes(name)
          set_bsdf_inputs(
              bsdf,
              base_color=base_rgba,
              roughness=roughness,
              specular=0.52,
              coat=coat,
              coat_roughness=0.18,
          )
          tex_coord = nodes.new("ShaderNodeTexCoord")
          noise = nodes.new("ShaderNodeTexNoise")
          noise.inputs["Scale"].default_value = noise_scale
          noise.inputs["Detail"].default_value = 6.0
          noise.inputs["Roughness"].default_value = 0.55
          bump = nodes.new("ShaderNodeBump")
          bump.inputs["Strength"].default_value = bump_strength
          bump.inputs["Distance"].default_value = 0.0002
          links.new(tex_coord.outputs["Object"], noise.inputs["Vector"])
          links.new(noise.outputs["Fac"], bump.inputs["Height"])
          links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
          links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
          return mat

        def make_frosted_translucent_pc(name, tint_rgba=(0.88, 0.95, 1.0, 1.0), roughness=0.22, transmission=0.78, ior=1.585):
          mat, _nodes, links, out, bsdf = _new_material_nodes(name)
          set_bsdf_inputs(
              bsdf,
              base_color=tint_rgba,
              roughness=roughness,
              ior=ior,
              transmission=transmission,
              coat=0.25,
              coat_roughness=0.06,
          )
          links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
          return mat

        def make_metal(name, base_rgba=(0.80, 0.82, 0.85, 1.0), roughness=0.22, metallic=0.96, anisotropic=0.35):
          mat, _nodes, links, out, bsdf = _new_material_nodes(name)
          set_bsdf_inputs(
              bsdf,
              base_color=base_rgba,
              metallic=metallic,
              roughness=roughness,
              anisotropic=anisotropic,
          )
          links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
          return mat

        def make_ar_cover_glass_mat(name="AR_CoverGlass"):
          mat, nodes, links, out, _bsdf = _new_material_nodes(name, add_bsdf=False)
          lp = nodes.new("ShaderNodeLightPath")
          transp = nodes.new("ShaderNodeBsdfTransparent")
          glossy = nodes.new("ShaderNodeBsdfGlossy")
          glossy.inputs["Color"].default_value = (0.85, 0.93, 1.0, 1.0)
          glossy.inputs["Roughness"].default_value = 0.015
          fresnel = nodes.new("ShaderNodeFresnel")
          fresnel.inputs["IOR"].default_value = 1.16
          math_mul = nodes.new("ShaderNodeMath")
          math_mul.operation = "MULTIPLY"
          math_mul.inputs[1].default_value = 0.14
          mix_cam = nodes.new("ShaderNodeMixShader")
          mix_ray = nodes.new("ShaderNodeMixShader")
          links.new(fresnel.outputs["Fac"], math_mul.inputs[0])
          links.new(math_mul.outputs["Value"], mix_cam.inputs["Fac"])
          links.new(transp.outputs["BSDF"], mix_cam.inputs[1])
          links.new(glossy.outputs["BSDF"], mix_cam.inputs[2])
          links.new(lp.outputs["Is Camera Ray"], mix_ray.inputs["Fac"])
          links.new(transp.outputs["BSDF"], mix_ray.inputs[1])
          links.new(mix_cam.outputs["Shader"], mix_ray.inputs[2])
          links.new(mix_ray.outputs["Shader"], out.inputs["Surface"])
          return mat

        def make_ips_screen_mat(name, png_path, emission_strength=2.35):
          mat, nodes, links, out, _bsdf = _new_material_nodes(name, add_bsdf=False)
          tex = nodes.new("ShaderNodeTexImage")
          if png_path and os.path.isfile(png_path):
            img = bpy.data.images.load(png_path)
            tex.image = img
          tex.interpolation = "Closest"
          tex.extension = "CLIP"
          emit = nodes.new("ShaderNodeEmission")
          emit.inputs["Strength"].default_value = emission_strength
          links.new(tex.outputs["Color"], emit.inputs["Color"])
          links.new(emit.outputs["Emission"], out.inputs["Surface"])
          return mat

        def make_dual_ray_led_mat(name, color_rgba=(0.05, 0.92, 0.78, 1.0), cam_strength=4.8, bounce_strength=1.15):
          mat, nodes, links, out, _bsdf = _new_material_nodes(name, add_bsdf=False)
          lp = nodes.new("ShaderNodeLightPath")
          emit_cam = nodes.new("ShaderNodeEmission")
          emit_cam.inputs["Color"].default_value = color_rgba
          emit_cam.inputs["Strength"].default_value = cam_strength
          emit_bounce = nodes.new("ShaderNodeEmission")
          emit_bounce.inputs["Color"].default_value = color_rgba
          emit_bounce.inputs["Strength"].default_value = bounce_strength
          mix = nodes.new("ShaderNodeMixShader")
          links.new(lp.outputs["Is Camera Ray"], mix.inputs["Fac"])
          links.new(emit_bounce.outputs["Emission"], mix.inputs[1])
          links.new(emit_cam.outputs["Emission"], mix.inputs[2])
          links.new(mix.outputs["Shader"], out.inputs["Surface"])
          return mat

        def make_pcb_mat(name="Matte_PCB", solder_mask_rgba=(0.02, 0.22, 0.12, 1.0), copper_gold_rgba=(0.94, 0.76, 0.30, 1.0)):
          mat, nodes, links, out, bsdf = _new_material_nodes(name)
          tex_coord = nodes.new("ShaderNodeTexCoord")
          vor = nodes.new("ShaderNodeTexVoronoi")
          vor.feature = "F1"
          vor.distance = "MANHATTAN"
          vor.inputs["Scale"].default_value = 190.0
          vor.inputs["Randomness"].default_value = 0.65
          ramp = nodes.new("ShaderNodeValToRGB")
          ramp.color_ramp.elements[0].position = 0.07
          ramp.color_ramp.elements[0].color = copper_gold_rgba
          ramp.color_ramp.elements[1].position = 0.10
          ramp.color_ramp.elements[1].color = solder_mask_rgba
          metal_ramp = nodes.new("ShaderNodeValToRGB")
          metal_ramp.color_ramp.elements[0].position = 0.07
          metal_ramp.color_ramp.elements[0].color = (0.95, 0.95, 0.95, 1.0)
          metal_ramp.color_ramp.elements[1].position = 0.10
          metal_ramp.color_ramp.elements[1].color = (0.0, 0.0, 0.0, 1.0)
          bump = nodes.new("ShaderNodeBump")
          bump.inputs["Strength"].default_value = 0.08
          bump.inputs["Distance"].default_value = 0.00015
          set_bsdf_inputs(bsdf, roughness=0.26, coat=0.35, coat_roughness=0.14)
          links.new(tex_coord.outputs["Object"], vor.inputs["Vector"])
          links.new(vor.outputs["Distance"], ramp.inputs["Fac"])
          links.new(vor.outputs["Distance"], metal_ramp.inputs["Fac"])
          links.new(vor.outputs["Distance"], bump.inputs["Height"])
          links.new(ramp.outputs["Color"], bsdf.inputs["Base Color"])
          links.new(metal_ramp.outputs["Color"], bsdf.inputs["Metallic"])
          links.new(bump.outputs["Normal"], bsdf.inputs["Normal"])
          links.new(bsdf.outputs["BSDF"], out.inputs["Surface"])
          return mat

        def make_li_po_pouch_mat(name="LiPo_Pouch"):
          return make_metal(name, base_rgba=(0.76, 0.78, 0.81, 1.0), roughness=0.29, metallic=0.90, anisotropic=0.45)

        def create_uv_quad(name, width_m, height_m, z_m=0.0, mat=None, parent=None, location=(0.0, 0.0, 0.0)):
          mesh = bpy.data.meshes.new(name + "_Mesh")
          obj = bpy.data.objects.new(name, mesh)
          bpy.context.collection.objects.link(obj)
          bm = bmesh.new()
          hw, hh = width_m * 0.5, height_m * 0.5
          v0 = bm.verts.new((-hw, -hh, z_m))
          v1 = bm.verts.new((hw, -hh, z_m))
          v2 = bm.verts.new((hw, hh, z_m))
          v3 = bm.verts.new((-hw, hh, z_m))
          face = bm.faces.new((v0, v1, v2, v3))
          uv_layer = bm.loops.layers.uv.new("UVMap")
          uvs = [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
          for loop, uv in zip(face.loops, uvs):
            loop[uv_layer].uv = uv
          bm.to_mesh(mesh)
          bm.free()
          if mat is not None:
            obj.data.materials.append(mat)
          if parent is not None:
            obj.parent = parent
          obj.location = Vector(location)
          return obj

        def create_studio_cyclorama(
            color_rgba=(0.115, 0.125, 0.145, 1.0),
            roughness=0.46,
            z_floor=None,
            *,
            floor_z=None,
            ground_z=None,
            z_min=None,
            z=None,
            size=2.6,
            **_extra_kwargs,
        ):
          eff_z_floor = next(
              (float(v) for v in (z_floor, floor_z, ground_z, z_min, z) if v is not None),
              0.0,
          )
          bpy.ops.mesh.primitive_plane_add(
              size=float(size), location=(0.0, 0.45, eff_z_floor)
          )
          floor = bpy.context.active_object
          floor.name = "Studio_Cyclorama"
          bm = bmesh.new()
          bm.from_mesh(floor.data)
          back_edges = [e for e in bm.edges if all(v.co.y > 1.1 for v in e.verts)]
          if back_edges:
            ret = bmesh.ops.extrude_edge_only(bm, edges=back_edges)
            for ele in ret["geom"]:
              if isinstance(ele, bmesh.types.BMVert):
                ele.co.z += 1.3
          bm.to_mesh(floor.data)
          bm.free()
          bev = floor.modifiers.new("Bevel", "BEVEL")
          bev.width = 0.35
          bev.segments = 12
          sub = floor.modifiers.new("Subsurf", "SUBSURF")
          sub.levels = 1
          sub.render_levels = 1
          _apply_auto_smooth(floor, 60.0)
          cyc_mat = make_satin_plastic("Cyclorama_Mat", color_rgba, roughness=roughness, bump_strength=0.012, coat=0.02)
          floor.data.materials.append(cyc_mat)
          return floor

        def add_area_light(name, location, aim_at, energy, size_x, size_y, color=(1.0, 1.0, 1.0)):
          light_data = bpy.data.lights.new(name=name, type="AREA")
          light_data.energy = energy
          light_data.shape = "RECTANGLE"
          light_data.size = size_x
          light_data.size_y = size_y
          light_data.color = color
          light_obj = bpy.data.objects.new(name=name, object_data=light_data)
          bpy.context.collection.objects.link(light_obj)
          light_obj.location = Vector(location)
          direction = Vector(aim_at) - light_obj.location
          light_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
          return light_obj

        def setup_studio_softbox_rig(
            target_center=(0.0, 0.0, 0.025),
            scale_factor=1.0,
            *,
            target=None,
            scale=None,
        ):
          eff_target = target if target is not None else target_center
          tc = Vector(eff_target)
          eff_scale = scale if scale is not None else scale_factor
          sf = max(0.35, float(eff_scale))
          e_scale = sf * sf
          lights = [
              add_area_light(
                  "Key_Softbox",
                  tuple(tc + Vector((-0.34 * sf, -0.18 * sf, 0.34 * sf))),
                  tuple(tc),
                  energy=1.85 * e_scale,
                  size_x=0.32 * sf,
                  size_y=0.24 * sf,
                  color=(1.0, 0.96, 0.91),
              ),
              add_area_light(
                  "Fill_Softbox",
                  tuple(tc + Vector((0.38 * sf, -0.22 * sf, 0.24 * sf))),
                  tuple(tc),
                  energy=0.85 * e_scale,
                  size_x=0.36 * sf,
                  size_y=0.26 * sf,
                  color=(0.88, 0.94, 1.0),
              ),
              add_area_light(
                  "Rim_BackLight",
                  tuple(tc + Vector((0.06 * sf, 0.34 * sf, 0.32 * sf))),
                  tuple(tc),
                  energy=2.20 * e_scale,
                  size_x=0.42 * sf,
                  size_y=0.14 * sf,
                  color=(0.95, 0.98, 1.0),
              ),
              add_area_light(
                  "Left_Seam_Rim",
                  tuple(tc + Vector((-0.38 * sf, 0.08 * sf, 0.18 * sf))),
                  tuple(tc),
                  energy=1.15 * e_scale,
                  size_x=0.26 * sf,
                  size_y=0.16 * sf,
                  color=(0.90, 0.95, 1.0),
              ),
              add_area_light(
                  "Bg_Wash",
                  tuple(tc + Vector((0.0, 0.25 * sf, 0.36 * sf))),
                  tuple(tc + Vector((0.0, 0.85 * sf, 0.12 * sf))),
                  energy=2.60 * e_scale,
                  size_x=0.65 * sf,
                  size_y=0.35 * sf,
                  color=(0.90, 0.94, 1.0),
              ),
          ]
          return lights

        def add_studio_camera(
            location=(0.145, -0.175, 0.135),
            aim_at=None,
            lens_mm=None,
            fstop=5.6,
            dof_distance=0.0,
            *,
            target=None,
            look_at=None,
            look_at_point=None,
            fov_deg=None,
            focal_length_mm=None,
            sensor_width_mm=36.0,
            name="StudioCam",
            **_extra_kwargs,
        ):
          eff_aim = next(
              (v for v in (aim_at, target, look_at, look_at_point) if v is not None),
              (0.0, 0.0, 0.022),
          )
          sensor_w = float(sensor_width_mm or 36.0)
          if lens_mm is not None:
            eff_lens = float(lens_mm)
          elif focal_length_mm is not None:
            eff_lens = float(focal_length_mm)
          elif fov_deg is not None:
            clamped_fov = max(1.0, min(175.0, float(fov_deg)))
            eff_lens = (0.5 * sensor_w) / math.tan(math.radians(clamped_fov) * 0.5)
          else:
            eff_lens = 68.0
          cam_data = bpy.data.cameras.new(str(name or "StudioCam"))
          cam_data.lens = eff_lens
          cam_data.sensor_width = sensor_w
          cam_data.clip_start = 0.002
          cam_data.clip_end = 25.0
          cam_data.dof.use_dof = True
          cam_obj = bpy.data.objects.new(str(name or "StudioCam"), cam_data)
          bpy.context.collection.objects.link(cam_obj)
          cam_obj.location = Vector(location)
          direction = Vector(eff_aim) - cam_obj.location
          if direction.length > 1e-8:
            cam_obj.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
          cam_data.dof.focus_distance = float(dof_distance) if dof_distance > 0 else max(0.01, direction.length)
          cam_data.dof.aperture_fstop = float(fstop)
          bpy.context.scene.camera = cam_obj
          return cam_obj

        def _make_angle_record(ang_idx, ang_spec, az_val, el_val, out_path, render_time_s):
          return {{
              "name": str(ang_spec.get("name", f"view_{{ang_idx + 1}}")),
              "azimuth_deg": az_val,
              "elevation_deg": el_val,
              "az_deg": az_val,
              "el_deg": el_val,
              "output_png_path": out_path,
              "path": out_path,
              "render_time_s": render_time_s,
          }}

        def _copy_primary_angle_output(angle_records):
          if angle_records and os.path.isfile(angle_records[0]["output_png_path"]):
            src_png = angle_records[0]["output_png_path"]
            if os.path.abspath(src_png) != os.path.abspath(output_png_path):
              os.makedirs(os.path.dirname(os.path.abspath(output_png_path)), exist_ok=True)
              shutil.copyfile(src_png, output_png_path)

        def _render_angle_views(angle_specs, aim_pt, base_dist, default_lens, fstop, render_fn):
          results = []
          for ang_idx, ang_spec in enumerate(angle_specs):
            az_val = float(ang_spec.get("azimuth_deg", 38.0))
            el_val = float(ang_spec.get("elevation_deg", 28.0))
            az_rad = math.radians(az_val)
            el_rad = math.radians(max(-85.0, min(85.0, el_val)))
            dist_r = base_dist * float(ang_spec.get("distance_scale", 1.0))
            eff_aim_v = tuple(ang_spec["aim_at"]) if ang_spec.get("aim_at") else aim_pt
            a_loc = (
                tuple(ang_spec["location"])
                if ang_spec.get("location")
                else (
                    eff_aim_v[0] + dist_r * math.cos(el_rad) * math.sin(az_rad),
                    eff_aim_v[1] - dist_r * math.cos(el_rad) * math.cos(az_rad),
                    eff_aim_v[2] + dist_r * math.sin(el_rad),
                )
            )
            a_lens = float(ang_spec["lens_mm"]) if ang_spec.get("lens_mm") is not None else default_lens
            add_studio_camera(
                location=a_loc,
                aim_at=eff_aim_v,
                lens_mm=a_lens,
                fstop=fstop,
                name=f"StudioCam_{{ang_spec.get('name', ang_idx)}}",
            )
            a_out = str(ang_spec["output_path"])
            os.makedirs(os.path.dirname(os.path.abspath(a_out)), exist_ok=True)
            bpy.context.scene.render.filepath = a_out
            _v_t0 = time.monotonic()
            render_fn(write_still=True)
            _v_dt = round(time.monotonic() - _v_t0, 3)
            results.append(_make_angle_record(ang_idx, ang_spec, az_val, el_val, a_out, _v_dt))
          _copy_primary_angle_output(results)
          return results

        def _resolve_preset_material(idx, spec):
          mat_kind = str(spec.get("material") or "").strip().lower()
          part_name = str(spec.get("name") or f"Part_{{idx+1}}")
          rgba = spec.get("color")
          if isinstance(rgba, (list, tuple)) and len(rgba) >= 3:
            rgba = (float(rgba[0]), float(rgba[1]), float(rgba[2]), float(rgba[3]) if len(rgba) > 3 else 1.0)
          else:
            rgba = None
          name_low = part_name.lower()
          if not mat_kind:
            if "pcb" in name_low or "board" in name_low:
              mat_kind = "pcb"
            elif "glass" in name_low or "lens" in name_low:
              mat_kind = "ar_glass"
            elif "diffuser" in name_low or "lightpipe" in name_low or "frosted" in name_low:
              mat_kind = "frosted_pc"
            elif "lipo" in name_low or "battery" in name_low:
              mat_kind = "lipo"
            elif "metal" in name_low or "bracket" in name_low or "screw" in name_low or "heatsink" in name_low:
              mat_kind = "metal"
            else:
              mat_kind = "satin_plastic"

          palette = [
              (0.95, 0.25, 0.14, 1.0),
              (0.11, 0.13, 0.17, 1.0),
              (0.15, 0.56, 0.62, 1.0),
              (0.92, 0.90, 0.85, 1.0),
              (0.96, 0.72, 0.14, 1.0),
          ]
          default_rgba = rgba or palette[idx % len(palette)]
          if mat_kind == "pcb":
            return make_pcb_mat(f"Mat_{{part_name}}", solder_mask_rgba=rgba or (0.02, 0.22, 0.12, 1.0))
          if mat_kind in ("ar_glass", "cover_glass", "glass"):
            return make_ar_cover_glass_mat(f"Mat_{{part_name}}")
          if mat_kind in ("frosted_pc", "translucent", "diffuser"):
            return make_frosted_translucent_pc(f"Mat_{{part_name}}", tint_rgba=rgba or (0.88, 0.95, 1.0, 1.0))
          if mat_kind in ("lipo", "lipo_pouch"):
            return make_li_po_pouch_mat(f"Mat_{{part_name}}")
          if mat_kind == "gold":
            return make_metal(
                f"Mat_{{part_name}}",
                base_rgba=rgba or (0.94, 0.74, 0.28, 1.0),
                roughness=float(spec.get("roughness", 0.18)),
                metallic=0.98,
            )
          if mat_kind in ("metal", "aluminum", "steel", "titanium", "brass", "copper"):
            return make_metal(
                f"Mat_{{part_name}}",
                base_rgba=rgba or (0.80, 0.82, 0.85, 1.0),
                roughness=float(spec.get("roughness", 0.22)),
            )
          if mat_kind == "led":
            return make_dual_ray_led_mat(f"Mat_{{part_name}}", color_rgba=rgba or (0.05, 0.92, 0.78, 1.0))
          return make_satin_plastic(
              f"Mat_{{part_name}}",
              base_rgba=default_rgba,
              roughness=float(spec.get("roughness", 0.28)),
          )

        user_code = {python_code!r}
        _blender_code_filename = {blender_code_filename!r}
        for _gemcad_pp in reversed({py_path_entries!r}):
          if _gemcad_pp and _gemcad_pp not in sys.path:
            sys.path.insert(0, _gemcad_pp)
        rendered_angles_out = []
        _render_total_t0 = time.monotonic()
        def _export_blender_model(target_path):
          ext_l = os.path.splitext(target_path)[1].lower()
          os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
          if ext_l == ".glb":
            bpy.ops.export_scene.gltf(filepath=target_path, export_format="GLB")
          elif ext_l == ".gltf":
            bpy.ops.export_scene.gltf(filepath=target_path, export_format="GLTF_SEPARATE")
          elif ext_l == ".stl":
            if "stl_export" in dir(bpy.ops.wm):
              bpy.ops.wm.stl_export(filepath=target_path)
            else:
              bpy.ops.export_mesh.stl(filepath=target_path)
          elif ext_l == ".obj":
            if "obj_export" in dir(bpy.ops.wm):
              bpy.ops.wm.obj_export(filepath=target_path)
            else:
              bpy.ops.export_scene.obj(filepath=target_path)
          elif ext_l == ".fbx":
            bpy.ops.export_scene.fbx(filepath=target_path)
          elif ext_l in (".usd", ".usdc", ".usda"):
            bpy.ops.wm.usd_export(filepath=target_path)
          else:
            raise ValueError(f"Unsupported export extension: {{ext_l!r}}")

        if user_code.strip():
          start_ts = time.time()
          if input_blend_path:
            _apply_blend_render_overrides()
          else:
            configure_cycles_studio(
                samples=samples,
                res_x=resolution_x,
                res_y=resolution_y,
                exposure=0.0,
                engine=requested_engine,
                device=requested_device,
                preserve_world=False,
            )
          bpy.context.scene.render.filepath = output_png_path
          guard = _BlenderCompatAstGuard()
          try:
            parsed_ast = ast.parse(user_code, filename=_blender_code_filename, mode="exec")
            guarded_ast = ast.fix_missing_locations(guard.visit(parsed_ast))
            compiled_code = compile(guarded_ast, _blender_code_filename, "exec")
          except SyntaxError:
            compiled_code = compile(user_code, _blender_code_filename, "exec")
          _effective_explicit_samples = bool(guard.user_set_samples)
          _effective_explicit_adaptive_threshold = bool(guard.user_set_adaptive_threshold)
          ns = dict(globals())
          ns["__name__"] = "__main__"
          if {bool(resolved_script_path)!r}:
            ns["__file__"] = {resolved_script_path!r}
          exec(compiled_code, ns)
          if render_enabled and render_angles:
            existing_views = [
                a_spec for a_spec in render_angles
                if os.path.isfile(str(a_spec.get("output_path", "")))
                and os.path.getsize(str(a_spec.get("output_path", ""))) > 0
                and os.path.getmtime(str(a_spec.get("output_path", ""))) >= start_ts - 1.0
            ]
            if existing_views:
              for ang_idx, ang_spec in enumerate(existing_views):
                rendered_angles_out.append(_make_angle_record(
                    ang_idx,
                    ang_spec,
                    float(ang_spec.get("azimuth_deg", 38.0)),
                    float(ang_spec.get("elevation_deg", 28.0)),
                    str(ang_spec["output_path"]),
                    0.0,
                ))
              _copy_primary_angle_output(rendered_angles_out)
            else:
              subj_objs = [
                  o for o in bpy.context.scene.objects
                  if o.type == "MESH" and o.name not in ("Studio_Cyclorama", "Plane")
              ]
              if subj_objs:
                c_min = Vector((1e9, 1e9, 1e9))
                c_max = Vector((-1e9, -1e9, -1e9))
                for so in subj_objs:
                  for corner in so.bound_box:
                    wc = so.matrix_world @ Vector(corner)
                    c_min.x = min(c_min.x, wc.x)
                    c_min.y = min(c_min.y, wc.y)
                    c_min.z = min(c_min.z, wc.z)
                    c_max.x = max(c_max.x, wc.x)
                    c_max.y = max(c_max.y, wc.y)
                    c_max.z = max(c_max.z, wc.z)
                c_size = c_max - c_min
                c_aim = ((c_min.x + c_max.x) * 0.5, (c_min.y + c_max.y) * 0.5, (c_min.z + c_max.z) * 0.5)
                c_span = max(c_size.x, c_size.y, c_size.z, 0.04)
                c_dist = max(0.18, c_span * 2.8)
              else:
                c_aim = (0.0, 0.0, 0.02)
                c_dist = 0.25
              _user_render_fn = _guarded_blend_render if input_blend_path else _guarded_blender_render
              rendered_angles_out.extend(
                  _render_angle_views(render_angles, c_aim, c_dist, 68.0, 11.0, _user_render_fn)
              )
          if render_enabled and not (os.path.isfile(output_png_path) and os.path.getsize(output_png_path) > 0):
            scn_fp_raw = getattr(bpy.context.scene.render, "filepath", "") or ""
            scn_fp = bpy.path.abspath(scn_fp_raw) if scn_fp_raw else ""
            copied_existing = False
            for cand_fp in (scn_fp, f"{{scn_fp}}.png") if scn_fp else ():
              if (
                  cand_fp
                  and os.path.isfile(cand_fp)
                  and os.path.getsize(cand_fp) > 0
                  and os.path.getmtime(cand_fp) >= start_ts - 1.0
                  and os.path.abspath(cand_fp) != os.path.abspath(output_png_path)
              ):
                os.makedirs(os.path.dirname(os.path.abspath(output_png_path)), exist_ok=True)
                shutil.copy2(cand_fp, output_png_path)
                copied_existing = True
                break
            if not copied_existing:
              os.makedirs(os.path.dirname(os.path.abspath(output_png_path)), exist_ok=True)
              bpy.context.scene.render.filepath = output_png_path
              (_guarded_blend_render if input_blend_path else _guarded_blender_render)(write_still=True)
        elif input_blend_path and not input_specs:
          _apply_blend_render_overrides()
          bpy.context.scene.render.filepath = output_png_path
          if render_enabled:
            subj_objs = [
                o for o in bpy.context.scene.objects
                if o.type == "MESH" and o.name not in ("Studio_Cyclorama", "Plane")
            ]
            if subj_objs:
              c_min = Vector((1e9, 1e9, 1e9))
              c_max = Vector((-1e9, -1e9, -1e9))
              for so in subj_objs:
                for corner in so.bound_box:
                  wc = so.matrix_world @ Vector(corner)
                  c_min.x = min(c_min.x, wc.x)
                  c_min.y = min(c_min.y, wc.y)
                  c_min.z = min(c_min.z, wc.z)
                  c_max.x = max(c_max.x, wc.x)
                  c_max.y = max(c_max.y, wc.y)
                  c_max.z = max(c_max.z, wc.z)
              c_size = c_max - c_min
              c_aim = ((c_min.x + c_max.x) * 0.5, (c_min.y + c_max.y) * 0.5, (c_min.z + c_max.z) * 0.5)
              c_span = max(c_size.x, c_size.y, c_size.z, 0.04)
              c_dist = max(0.18, c_span * 2.8)
            else:
              c_aim = (0.0, 0.0, 0.02)
              c_dist = 0.25
            if anim_schedule and anim_frames_dir:
              os.makedirs(anim_frames_dir, exist_ok=True)
              prev_cam = bpy.context.scene.camera
              created_cams = []
              try:
                for f_spec in anim_schedule:
                  f_idx = int(f_spec["frame_index"])
                  az_val = float(f_spec.get("camera_azimuth_deg", 38.0))
                  el_val = float(f_spec.get("camera_elevation_deg", 28.0))
                  az_rad = math.radians(az_val)
                  el_rad = math.radians(max(-85.0, min(85.0, el_val)))
                  a_loc = (
                      c_aim[0] + c_dist * math.cos(el_rad) * math.sin(az_rad),
                      c_aim[1] - c_dist * math.cos(el_rad) * math.cos(az_rad),
                      c_aim[2] + c_dist * math.sin(el_rad),
                  )
                  cam_obj = add_studio_camera(
                      location=a_loc,
                      aim_at=c_aim,
                      lens_mm=68.0,
                      fstop=11.0,
                      name=f"AnimCam_{{f_idx:04d}}",
                  )
                  created_cams.append(cam_obj)
                  f_out = os.path.join(anim_frames_dir, f"frame_{{f_idx:04d}}.png")
                  bpy.context.scene.render.filepath = f_out
                  _guarded_blend_render(write_still=True)
                  rendered_anim_frames_out.append(f_out)
              finally:
                bpy.context.scene.camera = prev_cam
                for cam_obj in created_cams:
                  cam_data = getattr(cam_obj, "data", None)
                  try:
                    bpy.data.objects.remove(cam_obj, do_unlink=True)
                    if cam_data is not None and getattr(cam_data, "users", 1) == 0:
                      bpy.data.cameras.remove(cam_data)
                  except Exception:
                    pass
                bpy.context.scene.render.filepath = output_png_path
              if rendered_anim_frames_out and os.path.isfile(rendered_anim_frames_out[0]):
                shutil.copyfile(rendered_anim_frames_out[0], output_png_path)
            elif render_angles:
              rendered_angles_out.extend(
                  _render_angle_views(render_angles, c_aim, c_dist, 68.0, 11.0, _guarded_blend_render)
              )
            else:
              if bpy.context.scene.camera is None:
                add_studio_camera(
                    location=(c_aim[0] + c_dist * 0.62, c_aim[1] - c_dist * 0.72, c_aim[2] + c_dist * 0.48),
                    aim_at=c_aim,
                    lens_mm=68.0,
                    fstop=11.0,
                )
              bpy.context.scene.render.filepath = output_png_path
              _guarded_blend_render(write_still=True)
        else:
          if input_blend_path:
            _apply_blend_render_overrides()
            bpy.context.scene.render.filepath = output_png_path
          else:
            clear_scene()
            configure_cycles_studio(
                samples=samples,
                res_x=resolution_x,
                res_y=resolution_y,
                exposure=0.0,
                engine=requested_engine,
                device=requested_device,
                preserve_world=False,
            )
          root = bpy.data.objects.new("StudioAssemblyRoot", None)
          bpy.context.collection.objects.link(root)
          imported_objs = []
          n_parts = len(input_specs)
          for idx, spec in enumerate(input_specs):
            mat = _resolve_preset_material(idx, spec)
            scale_val = float(spec.get("scale", 0.001))
            if spec.get("location_m") is not None:
              loc_mm = [float(x) * 1000.0 for x in spec["location_m"]]
            else:
              loc_mm = spec.get("location_mm") or [0.0, 0.0, 0.0]
            rot_deg = spec.get("rotation_deg") or [0.0, 0.0, 0.0]
            if spec.get("explode_offset_m") is not None:
              exp_mm = [float(x) * 1000.0 for x in spec["explode_offset_m"]]
            else:
              exp_mm = spec.get("explode_offset_mm")
            if exp_mm is None and render_mode == "exploded" and n_parts > 1:
              tier_offset = (idx - (n_parts - 1) * 0.5) * explode_distance_mm
              exp_mm = [0.0, 0.0, tier_offset]
            elif exp_mm is None:
              exp_mm = [0.0, 0.0, 0.0]
            loc_m = (
                (float(loc_mm[0]) + float(exp_mm[0])) * 0.001,
                (float(loc_mm[1]) + float(exp_mm[1])) * 0.001,
                (float(loc_mm[2]) + float(exp_mm[2])) * 0.001,
            )
            rot_rad = (
                math.radians(float(rot_deg[0])),
                math.radians(float(rot_deg[1])),
                math.radians(float(rot_deg[2])),
            )
            obj = import_cad_mesh(
                spec["path"],
                name=str(spec.get("name") or f"Part_{{idx+1}}"),
                mat=mat,
                parent=root,
                scale=scale_val,
                location=loc_m,
                rotation_euler=rot_rad,
            )
            imported_objs.append(obj)

          bpy.context.view_layer.update()
          min_v = Vector((1e9, 1e9, 1e9))
          max_v = Vector((-1e9, -1e9, -1e9))
          for obj in imported_objs:
            for corner in obj.bound_box:
              wc = obj.matrix_world @ Vector(corner)
              min_v.x = min(min_v.x, wc.x)
              min_v.y = min(min_v.y, wc.y)
              min_v.z = min(min_v.z, wc.z)
              max_v.x = max(max_v.x, wc.x)
              max_v.y = max(max_v.y, wc.y)
              max_v.z = max(max_v.z, wc.z)
          if not imported_objs:
            min_v = Vector((-0.04, -0.04, 0.0))
            max_v = Vector((0.04, 0.04, 0.04))

          size_vec = max_v - min_v
          if section_plane and imported_objs:
            pad_m = max(0.02, max(size_vec.x, size_vec.y, size_vec.z) * 0.5)
            c_pt = (min_v + max_v) * 0.5
            x0, x1 = min_v.x - pad_m, max_v.x + pad_m
            y0, y1 = min_v.y - pad_m, max_v.y + pad_m
            z0, z1 = min_v.z - pad_m, max_v.z + pad_m
            if section_plane in ("y", "xz"):
              y1 = c_pt.y + section_offset_m
            elif section_plane in ("x", "yz"):
              x0 = c_pt.x + section_offset_m
            elif section_plane in ("z", "xy"):
              z0 = c_pt.z + section_offset_m
            else:
              # "quarter" / "cutaway": removes (+X, -Y) front-right octant facing camera.
              x0 = c_pt.x + section_offset_m
              y1 = c_pt.y - section_offset_m
            bpy.ops.mesh.primitive_cube_add(
                size=1.0,
                location=(0.5 * (x0 + x1), 0.5 * (y0 + y1), 0.5 * (z0 + z1)),
            )
            cutter_obj = bpy.context.active_object
            cutter_obj.name = "_SectionCutter"
            cutter_obj.scale = (max(0.001, x1 - x0), max(0.001, y1 - y0), max(0.001, z1 - z0))
            bpy.context.view_layer.update()
            for obj in imported_objs:
              if obj.type != "MESH" or not obj.data or not len(obj.data.polygons):
                continue
              try:
                bmod = obj.modifiers.new("GemcadSectionCut", "BOOLEAN")
                bmod.operation = "DIFFERENCE"
                bmod.object = cutter_obj
                if hasattr(bmod, "solver"):
                  bmod.solver = "EXACT"
                bpy.context.view_layer.objects.active = obj
                bpy.ops.object.modifier_apply(modifier=bmod.name)
              except Exception:
                try:
                  if "GemcadSectionCut" in obj.modifiers:
                    obj.modifiers["GemcadSectionCut"].solver = "FAST"
                    bpy.context.view_layer.objects.active = obj
                    bpy.ops.object.modifier_apply(modifier="GemcadSectionCut")
                except Exception:
                  pass
            bpy.data.objects.remove(cutter_obj, do_unlink=True)
            bpy.context.view_layer.update()

          if screen_texture_png and os.path.isfile(screen_texture_png):
            scr_mat = make_ips_screen_mat("IPS_LCD_Screen", screen_texture_png, emission_strength=1.45)
            lcd_candidates = [
                o for o in imported_objs
                if any(k in o.name.lower() for k in ("lcd", "display", "screen"))
            ]
            if lcd_candidates:
              lcd_o = lcd_candidates[0]
              l_min = Vector((min(c[0] for c in lcd_o.bound_box), min(c[1] for c in lcd_o.bound_box), min(c[2] for c in lcd_o.bound_box)))
              l_max = Vector((max(c[0] for c in lcd_o.bound_box), max(c[1] for c in lcd_o.bound_box), max(c[2] for c in lcd_o.bound_box)))
              cx = (l_min.x + l_max.x) * 0.5 + lcd_o.location.x
              cy = (l_min.y + l_max.y) * 0.5 + lcd_o.location.y
              cz = l_max.z + lcd_o.location.z + 0.00015
              scr_w = min((l_max.x - l_min.x), (l_max.y - l_min.y)) * 0.90
              scr_h = scr_w
            else:
              cx = (min_v.x + max_v.x) * 0.5
              cy = (min_v.y + max_v.y) * 0.5 + size_vec.y * 0.14
              cz = max_v.z - 0.0020
              scr_w = min(size_vec.x * 0.45, 0.0282)
              scr_h = scr_w
            create_uv_quad(
                "IPS_LCD_ActiveArea",
                width_m=scr_w,
                height_m=scr_h,
                z_m=cz,
                mat=scr_mat,
                parent=root,
                location=(cx, cy, 0.0),
            )
            ar_glass_mat = make_ar_cover_glass_mat("AR_CoverGlass")
            glass_q = create_uv_quad(
                "AR_CoverGlass_Quad",
                width_m=scr_w * 1.01,
                height_m=scr_h * 1.01,
                z_m=cz + 0.0003,
                mat=ar_glass_mat,
                parent=root,
                location=(cx, cy, 0.0),
            )
            glass_q.visible_shadow = False

          center_xy = Vector(((min_v.x + max_v.x) * 0.5, (min_v.y + max_v.y) * 0.5, 0.0))
          z_lift = -min_v.z + (0.012 if render_mode == "exploded" else 0.0002)
          root.location = Vector((-center_xy.x, -center_xy.y, z_lift))
          if render_mode != "exploded" and imported_objs:
            root.rotation_euler = Euler((math.radians(10.0), math.radians(-5.0), math.radians(-18.0)), "XYZ")
            bpy.context.view_layer.update()
            new_min_z = min(
                (obj.matrix_world @ Vector(c)).z
                for obj in imported_objs
                for c in obj.bound_box
            )
            root.location.z += -new_min_z + 0.0002

          bpy.context.view_layer.update()
          span = max(size_vec.x, size_vec.y, size_vec.z, 0.04)
          mid_z = (size_vec.z * 0.5) + (0.012 if render_mode == "exploded" else 0.0)

          if background_rgb_255 is not None:
            scn = bpy.context.scene
            bg_norm = (
                float(background_rgb_255[0]) / 255.0,
                float(background_rgb_255[1]) / 255.0,
                float(background_rgb_255[2]) / 255.0,
                1.0,
            )
            if scn.world and scn.world.node_tree:
              bg_n = scn.world.node_tree.nodes.get("Background")
              if bg_n:
                bg_n.inputs["Color"].default_value = bg_norm
                bg_n.inputs["Strength"].default_value = 1.0
            try:
              scn.view_settings.view_transform = "Standard"
              scn.view_settings.look = "None"
            except Exception:
              pass
          else:
            if (not input_blend_path) or ("Studio_Cyclorama" not in getattr(bpy.data, "objects", ()) and not any(o.type == "LIGHT" for o in bpy.context.scene.objects)):
              create_studio_cyclorama(z_floor=0.0)
          sf = max(0.5, span / 0.085)
          aim_pt = (0.0, 0.0, mid_z)
          if (not input_blend_path) or not any(o.type == "LIGHT" for o in bpy.context.scene.objects):
            setup_studio_softbox_rig(target_center=aim_pt, scale_factor=sf)
          cam_loc = (
              (0.145 if render_mode != "exploded" else 0.165) * sf,
              (-0.175 if render_mode != "exploded" else -0.215) * sf,
              (0.135 if render_mode != "exploded" else 0.155) * sf,
          )
          base_dist = math.sqrt(
              (cam_loc[0] - aim_pt[0]) ** 2
              + (cam_loc[1] - aim_pt[1]) ** 2
              + (cam_loc[2] - aim_pt[2]) ** 2
          )
          base_lens = 68.0 if render_mode != "exploded" else 62.0
          base_fstop = 11.0 if render_mode != "exploded" else 16.0
          rendered_angles_out = []
          if not render_enabled:
            if bpy.context.scene.camera is None:
              add_studio_camera(
                  location=cam_loc,
                  aim_at=aim_pt,
                  lens_mm=base_lens,
                  fstop=base_fstop,
              )
          elif anim_schedule and anim_frames_dir:
            base_part_state = {{
                o.name: (
                    (float(o.location.x), float(o.location.y), float(o.location.z)),
                    tuple(float(a) for a in getattr(o.rotation_euler, "angles", o.rotation_euler)),
                )
                for o in imported_objs
            }}
            for f_spec in anim_schedule:
              f_idx = int(f_spec["frame_index"])
              pt_map = f_spec.get("part_transforms") or {{}}
              for o in imported_objs:
                b_loc, b_rot = base_part_state[o.name]
                tf = pt_map.get(o.name) or pt_map.get("*")
                if tf:
                  tr = tf.get("translate_mm") or [0.0, 0.0, 0.0]
                  rt = tf.get("rotate_deg") or [0.0, 0.0, 0.0]
                  o.location = Vector((
                      b_loc[0] + float(tr[0]) * 0.001,
                      b_loc[1] + float(tr[1]) * 0.001,
                      b_loc[2] + float(tr[2]) * 0.001,
                  ))
                  o.rotation_euler = Euler((
                      b_rot[0] + math.radians(float(rt[0])),
                      b_rot[1] + math.radians(float(rt[1])),
                      b_rot[2] + math.radians(float(rt[2])),
                  ), "XYZ")
                else:
                  o.location = Vector(b_loc)
                  o.rotation_euler = Euler(b_rot, "XYZ")
              bpy.context.view_layer.update()
              az_val = float(f_spec.get("camera_azimuth_deg", 38.0))
              el_val = float(f_spec.get("camera_elevation_deg", 28.0))
              az_rad = math.radians(az_val)
              el_rad = math.radians(max(-85.0, min(85.0, el_val)))
              a_loc = (
                  aim_pt[0] + base_dist * math.cos(el_rad) * math.sin(az_rad),
                  aim_pt[1] - base_dist * math.cos(el_rad) * math.cos(az_rad),
                  aim_pt[2] + base_dist * math.sin(el_rad),
              )
              add_studio_camera(
                  location=a_loc,
                  aim_at=aim_pt,
                  lens_mm=base_lens,
                  fstop=base_fstop,
                  name=f"AnimCam_{{f_idx:04d}}",
              )
              f_out = os.path.join(anim_frames_dir, f"frame_{{f_idx:04d}}.png")
              bpy.context.scene.render.filepath = f_out
              (_guarded_blend_render if input_blend_path else bpy.ops.render.render)(write_still=True)
              rendered_anim_frames_out.append(f_out)
            if rendered_anim_frames_out and os.path.isfile(rendered_anim_frames_out[0]):
              shutil.copyfile(rendered_anim_frames_out[0], output_png_path)
          elif render_angles:
            _else_render_fn = _guarded_blend_render if input_blend_path else bpy.ops.render.render
            rendered_angles_out.extend(
                _render_angle_views(render_angles, aim_pt, base_dist, base_lens, base_fstop, _else_render_fn)
            )
          else:
            add_studio_camera(
                location=cam_loc,
                aim_at=aim_pt,
                lens_mm=base_lens,
                fstop=base_fstop,
            )
            bpy.context.scene.render.filepath = output_png_path
            (_guarded_blend_render if input_blend_path else bpy.ops.render.render)(write_still=True)

        export_error = ""
        if export_model_path:
          try:
            _export_blender_model(export_model_path)
          except Exception as _exp_exc:
            export_error = f"{{type(_exp_exc).__name__}}: {{_exp_exc}}"

        pack_warning = ""
        blend_save_error = ""
        try:
          os.makedirs(os.path.dirname(os.path.abspath(blend_out_path)), exist_ok=True)
          try:
            bpy.ops.file.pack_all()
          except Exception as _pack_exc:
            pack_warning = f"{{type(_pack_exc).__name__}}: {{_pack_exc}}"
          bpy.ops.wm.save_as_mainfile(filepath=blend_out_path)
        except Exception as _blend_exc:
          blend_save_error = f"{{type(_blend_exc).__name__}}: {{_blend_exc}}"

        scn = bpy.context.scene
        mesh_objs = [o for o in scn.objects if o.type == "MESH"]
        light_objs = [o for o in scn.objects if o.type == "LIGHT"]
        cam_objs = [o for o in scn.objects if o.type == "CAMERA"]
        all_objs = list(scn.objects)
        _max_summary_objs = 200
        objects_census = []
        for _o in all_objs[:_max_summary_objs]:
          _loc = getattr(_o, "location", None)
          _dim = getattr(_o, "dimensions", None)
          _parent = getattr(_o, "parent", None)
          _entry = {{
              "name": _o.name,
              "type": _o.type,
              "parent": _parent.name if _parent else "",
              "collections": [c.name for c in getattr(_o, "users_collection", ())],
              "location_m": [round(float(_loc.x), 5), round(float(_loc.y), 5), round(float(_loc.z), 5)] if _loc is not None else [0.0, 0.0, 0.0],
              "dimensions_m": [round(float(_dim.x), 5), round(float(_dim.y), 5), round(float(_dim.z), 5)] if _dim is not None else [0.0, 0.0, 0.0],
              "visible": bool(not getattr(_o, "hide_viewport", False) and not getattr(_o, "hide_render", False)),
          }}
          if _o.type == "MESH" and _o.data:
            _entry["polygons"] = len(getattr(_o.data, "polygons", ()))
            _entry["materials"] = [m.name for m in getattr(_o.data, "materials", ()) if m is not None]
            try:
              _wc = [_o.matrix_world @ Vector(_c) for _c in _o.bound_box]
              _entry["bbox_min_m"] = [round(min(v.x for v in _wc), 5), round(min(v.y for v in _wc), 5), round(min(v.z for v in _wc), 5)]
              _entry["bbox_max_m"] = [round(max(v.x for v in _wc), 5), round(max(v.y for v in _wc), 5), round(max(v.z for v in _wc), 5)]
            except Exception:
              pass
          objects_census.append(_entry)
        collections_census = [
            {{"name": c.name, "object_count": len(c.objects)}}
            for c in getattr(bpy.data, "collections", ())
        ]
        total_verts = sum(len(o.data.vertices) for o in mesh_objs if o.data)
        total_polys = sum(len(o.data.polygons) for o in mesh_objs if o.data)
        active_denoiser = ""
        if scn.render.engine == "CYCLES" and getattr(scn.cycles, "use_denoising", False):
          active_denoiser = str(getattr(scn.cycles, "denoiser", "") or "")
        summary_payload = {{
            "blender_version": bpy.app.version_string,
            "render_engine": scn.render.engine,
            "denoiser": active_denoiser,
            "use_denoising": bool(getattr(scn.cycles, "use_denoising", False)) if scn.render.engine == "CYCLES" else False,
            "use_adaptive_sampling": bool(getattr(scn.cycles, "use_adaptive_sampling", False)) if scn.render.engine == "CYCLES" else False,
            "adaptive_threshold": float(getattr(scn.cycles, "adaptive_threshold", 0.0)) if scn.render.engine == "CYCLES" else 0.0,
            "adaptive_min_samples": int(getattr(scn.cycles, "adaptive_min_samples", 0)) if scn.render.engine == "CYCLES" else 0,
            "cpu_no_denoiser_optimized": bool(_cpu_no_denoiser_optimized),
            "use_persistent_data": bool(getattr(scn.render, "use_persistent_data", False)),
            "samples": int(getattr(scn.cycles, "samples", samples)) if scn.render.engine == "CYCLES" else samples,
            "cycles_time_limit_s": round(float(getattr(scn.cycles, "time_limit", 0.0) or 0.0), 2) if scn.render.engine == "CYCLES" else 0.0,
            "max_bounces": int(getattr(scn.cycles, "max_bounces", 0)) if scn.render.engine == "CYCLES" else 0,
            "resolution": [int(scn.render.resolution_x), int(scn.render.resolution_y)],
            "view_transform": scn.view_settings.view_transform,
            "mesh_object_count": len(mesh_objs),
            "mesh_names": [o.name for o in mesh_objs],
            "light_count": len(light_objs),
            "material_count": len(bpy.data.materials),
            "material_names": [m.name for m in bpy.data.materials],
            "total_vertices": total_verts,
            "total_polygons": total_polys,
            "camera_name": scn.camera.name if scn.camera else "",
            "cameras": [o.name for o in cam_objs],
            "collections": collections_census,
            "objects": objects_census,
            "total_object_count": len(all_objs),
            "truncated_object_count": max(0, len(all_objs) - len(objects_census)),
            "cycles_device": str(getattr(scn.cycles, "device", _active_cycles_device)) if scn.render.engine == "CYCLES" else "",
            "cycles_backend": _active_cycles_backend if scn.render.engine == "CYCLES" else "",
            "input_blend_path": input_blend_path,
            "rendered": bool(render_enabled and os.path.isfile(output_png_path)),
            "blend_save_error": blend_save_error,
            "pack_warning": pack_warning,
            "export_model_path": export_model_path if (export_model_path and not export_error and os.path.isfile(export_model_path)) else "",
            "export_error": export_error,
            "draft_mode": bool(draft_mode),
            "total_render_time_s": round(time.monotonic() - _render_total_t0, 3),
            "rendered_angles": rendered_angles_out if "rendered_angles_out" in locals() else [],
            "rendered_views": rendered_angles_out if "rendered_angles_out" in locals() else [],
            "rendered_animation_frames": rendered_anim_frames_out,
        }}
        with open(summary_json_path, "w", encoding="utf-8") as fh:
          json.dump(summary_payload, fh, indent=2)
        """)
    pathlib.Path(driver_py_path).write_text(driver_src, encoding="utf-8")

    blender_cmd = [
        blender_bin,
        "-b",
        "--factory-startup",
        "--disable-autoexec",
    ]
    if resolved_blend_file:
      blender_cmd.append(resolved_blend_file)
    blender_cmd.extend([
        "--python-exit-code",
        "1",
        "-P",
        driver_py_path,
    ])
    try:
      proc, timeout_err = self.run_cmd_checked(
          blender_cmd,
          tool_name="blender_studio_render",
          cwd=eff_working_dir,
          env=exec_env,
          timeout_s=timeout_s,
          stage="cycles_render",
          remediation=(
              "Lower Cycles samples or output resolution if rendering exceeds"
              " the allowed budget."
          ),
      )
      if timeout_err is not None:
        return timeout_err
      assert proc is not None
    except OSError as exc:
      return {
          "status": "error",
          "tool": "blender_studio_render",
          "binary": blender_bin,
          "error": f"Failed to execute Blender binary ({exc}).",
          "remediation": (
              "On gWindows Cloudtops, third-party CAD/Studio binaries require a"
              " endpoint_policy Application Control exception"
              " (docs.local) or execution via the Linux"
              " Cloudtop / XBox Open-Source adapter (`backend='local'`)."
          ),
      }
    if proc.returncode != 0 or (render_enabled and not os.path.isfile(out_png)):
      err_res: dict[str, Any] = {
          "status": "error",
          "tool": "blender_studio_render",
          "exit_code": proc.returncode,
          "stdout": proc.stdout[-2000:],
          "stderr": proc.stderr[-2000:],
          "error": _format_blender_render_error(
              stderr=proc.stderr,
              stdout=proc.stdout,
              exit_code=proc.returncode,
              output_png_path=out_png,
          ),
      }
      if (
          "STEP-to-STL tessellation" in proc.stderr
          and "timed out" in proc.stderr
      ):
        err_res["timed_out"] = True
        err_res["timed_out_stage"] = "step_tessellation"
        err_res["timeout_s"] = eff_step_tess_timeout_s
      return err_res

    scene_summary: dict[str, Any] = {}
    if os.path.isfile(summary_json_path):
      try:
        scene_summary = json.loads(
            pathlib.Path(summary_json_path).read_text(encoding="utf-8")
        )
      except ValueError:
        scene_summary = {}

    blend_save_err = str(scene_summary.get("blend_save_error") or "")
    export_err = str(scene_summary.get("export_error") or "")
    has_out_png = render_enabled and os.path.isfile(out_png)
    if has_out_png:
      self.active_render_png_path = out_png
    has_blend_out = (not blend_save_err) and os.path.isfile(blend_out)
    if has_blend_out:
      self.active_blend_path = blend_out
    self.jobs_completed += 1
    rendered_angles_meta = (
        scene_summary.get("rendered_views")
        or scene_summary.get("rendered_angles")
        or []
    )
    output_png_paths = [
        str(item["output_png_path"])
        for item in rendered_angles_meta
        if isinstance(item, Mapping)
        and item.get("output_png_path")
        and os.path.isfile(str(item["output_png_path"]))
    ] or ([out_png] if has_out_png else [])
    active_denoiser = str(scene_summary.get("denoiser", "") or "")
    rendered_samples = int(
        scene_summary.get("samples", eff_samples) or eff_samples
    )
    anim_res: dict[str, Any] = {}
    anim_warnings: list[str] = []
    if is_animation:
      raw_anim_frames = list(
          scene_summary.get("rendered_animation_frames") or []
      )
      if (
          not raw_anim_frames
          and anim_frames_dir
          and os.path.isdir(anim_frames_dir)
      ):
        raw_anim_frames = sorted(
            os.path.join(anim_frames_dir, fn)
            for fn in os.listdir(anim_frames_dir)
            if fn.lower().endswith(".png")
        )
      try:
        pil_py = self._find_python_with_module("PIL")
        anim_res = _assemble_animation_from_frames(
            raw_anim_frames or [out_png],
            f"{out_stem_abs}.{eff_output_format}",
            output_format=eff_output_format,
            fps=eff_fps,
            fallback_python=pil_py,
        )
      finally:
        if anim_frames_dir and os.path.isdir(anim_frames_dir):
          shutil.rmtree(anim_frames_dir, ignore_errors=True)
      if not anim_res.get("ok"):
        return {
            "status": "error",
            "tool": "blender_studio_render",
            "error": str(
                anim_res.get("error") or "Failed to assemble animation frames."
            ),
            "warnings": anim_res.get("warnings", []),
        }
      anim_warnings = list(anim_res.get("warnings") or [])

    exported_ok_path = ""
    if (
        resolved_export_path
        and not export_err
        and os.path.isfile(resolved_export_path)
    ):
      exported_ok_path = resolved_export_path
    export_ext = (
        os.path.splitext(exported_ok_path)[1].lstrip(".").lower()
        if exported_ok_path
        else ""
    )
    explicit_render_arts: list[tuple[str, str]] = [
        (out_png if has_out_png else "", "render_png"),
        (blend_out if has_blend_out else "", "blend"),
        (
            exported_ok_path,
            f"export_{export_ext}" if export_ext else "export",
        ),
    ]
    if anim_res.get("animation_path"):
      explicit_render_arts.insert(
          0,
          (
              str(anim_res["animation_path"]),
              f"animation_{anim_res.get('output_format', eff_output_format)}",
          ),
      )
    for vp_p in output_png_paths:
      explicit_render_arts.append((vp_p, "view_png"))
    render_export_artifacts = _collect_export_artifacts(explicit_render_arts)

    anim_output_path = str(anim_res.get("animation_path") or "")
    if anim_output_path and os.path.isfile(anim_output_path):
      render_size_bytes = os.path.getsize(anim_output_path)
    elif has_out_png:
      render_size_bytes = os.path.getsize(out_png)
    else:
      render_size_bytes = 0

    all_warnings = list(anim_warnings)
    pack_warn = str(scene_summary.get("pack_warning") or "")
    if pack_warn:
      all_warnings.append(f"Failed to pack external assets: {pack_warn}")
    if blend_save_err:
      all_warnings.append(f"Failed to save .blend file: {blend_save_err}")
    elif raw_save_blend and not has_blend_out:
      all_warnings.append(
          f"Requested save_blend_path was not created: {blend_out}"
      )
    if export_err:
      all_warnings.append(f"Failed to export 3D model: {export_err}")
    elif resolved_export_path and not exported_ok_path:
      all_warnings.append(
          f"Requested export_path was not created: {resolved_export_path}"
      )

    eff_out_png = out_png if has_out_png else ""
    render_result: dict[str, Any] = {
        "status": "ok",
        "kernel": "blender_cycles",
        "mode": eff_mode,
        "rendered": bool(has_out_png),
        "png_paths": list(output_png_paths),
        "output_format": str(
            anim_res.get("output_format") or eff_output_format
        ),
        "requested_output_format": eff_output_format,
        "preserve_step_colors": bool(preserve_step_colors),
        "background_color": eff_bg_label,
        "draft": is_draft,
        "blender_binary": blender_bin,
        "blender_version": scene_summary.get("blender_version", ""),
        "render_engine": scene_summary.get("render_engine", "CYCLES"),
        "cycles_device": scene_summary.get("cycles_device", ""),
        "cycles_backend": scene_summary.get("cycles_backend", ""),
        "denoiser": active_denoiser,
        "output_png_path": eff_out_png,
        "output_png_paths": output_png_paths,
        "rendered_views": rendered_angles_meta,
        "rendered_angles": rendered_angles_meta,
        "render_png": eff_out_png,
        "viewport_png": eff_out_png,
        "blend_path": blend_out if has_blend_out else "",
        "input_blend_path": resolved_blend_file,
        "exported_model_path": exported_ok_path,
        "render_size_bytes": render_size_bytes,
        "scene_summary": scene_summary,
        "export_artifacts": render_export_artifacts,
    }
    if anim_res.get("animation_path"):
      render_result["animation_path"] = str(anim_res["animation_path"])
      render_result["output_gif_path"] = str(
          anim_res.get("output_gif_path") or ""
      )
      render_result["output_mp4_path"] = str(
          anim_res.get("output_mp4_path") or ""
      )
      render_result["frame_count"] = int(anim_res.get("frame_count") or 0)
      render_result["fps"] = int(anim_res.get("fps") or eff_fps)
    if all_warnings:
      render_result["warnings"] = all_warnings
    if render_enabled and not active_denoiser and rendered_samples > 128:
      render_result["speedup_tip"] = (
          f"Rendered {rendered_samples} CPU Cycles samples without"
          " OpenImageDenoise (denoiser==''). For 5-15x faster iteration: (1)"
          " pass `draft=True` (640x480, 24 adaptive samples) for layout/fit"
          " checks, (2) batch multiple angles in one call via `views_json`"
          ' (e.g. `["iso", "front", "top", "side"]`) to avoid repeated'
          " Blender startup and BVH rebuilds, or (3) install a portable"
          " official Blender build with OIDN under"
          " `~/.gemini/gemcad_tools/blender-<ver>/blender` (or"
          " `~/.local/opt/blender-<ver>/blender` / `GEMCAD_BLENDER_BIN`) so"
          " 32-64 denoised samples match 300+ raw CPU samples."
      )
    return render_result

  def cots_search_and_fetch_part(
      self,
      query: str = "",
      catalog: str = "auto",
      action: str = "search_and_fetch",
      part_number: str = "",
      parameters_json: str = "",
      output_dir: str = "",
      export_formats: str = "step,stl,datasheet,footprint",
      render_preview: bool = True,
      batch_parts: list | None = None,  # pylint: disable=g-bare-generic
      queries: list | None = None,  # pylint: disable=g-bare-generic
      require_3d_geometry: bool | None = None,
      timeout_s: float | None = None,
      local_step_path: str = "",
      local_datasheet_path: str = "",
  ) -> dict[str, Any]:
    """Searches COTS libraries and fetches/generates 3D CAD (.STEP/.STL), KiCad footprints & datasheets.

    Implements GemCAD's 4-pillar Terms-of-Service-compliant COTS architecture:
      1. **Local Parametric & Local Libraries**: Built-in Apache-2.0
         `maker_cots` robotics/maker library (`sg90`, `mg996r`, `n20_gearmotor`,
         `cubemars_ak60_6`, `gt2_20t_pulley`, `raspberrypi_pi_5`,
         `realsense_d435i`, `xiao_esp32s3_sense`, `buck_5v5a`, `xt60e_m`,
         `potentiometer_wh148`, `oled_1_3_i2c`, `iso_shcs_*`,
         `heat_set_insert_*`,
         `fdm_clearance_rules`), ISO/DIN/ASME/JEDEC parametric OpenCASCADE
         generators (`bd_warehouse` + `build123d`), local installed KiCad and
         FreeCAD 3D model libraries, and public open-source Git CAD repos
         (`kicad_3d`, `adafruit`, `sparkfun`, `freecad_library`).
      2. **User-Configured Official APIs**: Official DigiKey API v4, Mouser
         Search API, and Nexar/Octopart GraphQL API via
         `gemcad_service_connectors`
         or user environment credentials.
      3. **Official Web URL Guidance**: Direct browser URLs to official
         manufacturer/distributor search pages (never scraping or CAPTCHA
         bypass).
      4. **Explicit Local Ingest (`action='ingest_local'`)**: Ingests and
         B-Rep-verifies user-supplied `.step`/`.stp`/`.stl` and `.pdf`
         datasheets.

    Args:
      query: Natural-language search query, MPN, or standard designation (e.g.
        `'M3x10 socket head cap screw'`, `'Raspberry Pi 5'`, `'SG90 servo'`,
        `'608-2RS bearing'`, `'STM32G431 QFN-48'`, `'NEMA 17'`).
      catalog: `'auto'` or one of `'maker_cots'`, `'iso_standards'` (alias
        `'mcmaster'`), `'misumi'`, `'8020_openbuilds'`, `'sdpsi_khk'`,
        `'thorlabs'`, `'digikey'`, `'mouser'`, `'nexar_octopart'`,
        `'local_libraries'`, `'kicad_3d'`, `'adafruit'`, `'sparkfun'`,
        `'freecad_library'`, `'local_ingest'`.
      action: `'list_catalogs'`, `'search'`, `'search_and_fetch'` (`'fetch'`),
        or `'ingest_local'`.
      part_number: Optional explicit standard designation or MPN override.
      parameters_json: Optional JSON dict of parametric overrides (e.g.
        `'{"size": "M4-0.7", "length_mm": 16.0, "module": 1.5, "teeth": 24}'`).
      output_dir: Destination folder for CAD, footprint, and datasheet files;
        defaults to `self.scratch_dir`.
      export_formats: Comma-separated output formats
        (`'step,stl,datasheet,footprint'`).
      render_preview: Whether to render a 4-view orthographic + isometric PNG
        inspection sheet (`viewport_png`).
      batch_parts: Optional list of COTS part request dicts (e.g. `[{"query":
        "M3x10 SHCS"}, {"query": "SG90 servo"}]`) fetched concurrently in a
        single MCP tool call.
      queries: Optional list of query strings fetched concurrently in batch
        mode.
      require_3d_geometry: Optional override controlling whether missing
        `build123d` returns `status="needs_setup"` (`True`) or returns catalog
        metadata/specs/datasheets with `status="ok"` (`False`). Defaults to
        inferring from `export_formats` (`step`/`stl`).
      timeout_s: Optional execution timeout in seconds.
      local_step_path: Optional local `.step`/`.stp`/`.stl` path for Pillar 4
        explicit local CAD ingest (`action='ingest_local'`).
      local_datasheet_path: Optional local `.pdf` datasheet path for Pillar 4
        explicit local datasheet ingest.

    Returns:
      Structured dictionary with matched candidates, generated/ingested `.step`,
      `.stl`, `.kicad_mod`, `_datasheet.pdf`, `_datasheet.json`,
      `_datasheet.md`,
      `viewport_png`, OpenCASCADE B-Rep metrology, official distributor search
      URLs, and `mating_and_integration_specs`.
    """
    result = _opensource_cots.execute_cots_search_and_fetch(
        session=self,
        query=query,
        catalog=catalog,
        action=action,
        part_number=part_number,
        parameters_json=parameters_json,
        output_dir=output_dir,
        export_formats=export_formats,
        render_preview=render_preview,
        batch_parts=batch_parts,
        queries=queries,
        require_3d_geometry=require_3d_geometry,
        timeout_s=timeout_s,
        local_step_path=local_step_path,
        local_datasheet_path=local_datasheet_path,
        format_subprocess_error_message=format_subprocess_error_message,
        parse_stl_triangles_and_metrology=parse_stl_triangles_and_metrology,
        render_multiview_triangles_png=render_multiview_triangles_png,
        normalize_optional_timeout=_normalize_optional_timeout,
        set_active_cancel_event=set_active_cancel_event,
    )
    if _maker_cots_catalog is None and isinstance(result, dict):
      result["maker_cots_unavailable"] = (
          _maker_cots_import_error or "maker_cots catalog module not loaded"
      )
    return result


def build_opensource_cad_customization_spec(
    session: OpenSourceCadStatefulSession,
) -> Any:
  """Wraps `OpenSourceCadStatefulSession` methods into a Antigravity `CustomizationSpec`.

  Args:
    session: Active `OpenSourceCadStatefulSession` instance.

  Returns:
    `types.CustomizationSpec` (or standalone stub) exposing the open-source
    CAD/ECAD/CAE tools with clean MCP-compatible parameter signatures (no
    `VAR_KEYWORD` `**kwargs` so `mcp_customization_transport` can append
    `KEYWORD_ONLY` `ctx_`).
  """

  def os_cad_capabilities_audit(
      force_refresh: bool = False,
      fast_check: bool = False,
  ) -> dict[str, Any]:
    """Audits local/container installation and versions of open-source CAD/ECAD/CAE kernels.

    Probes FreeCAD (`freecadcmd`), CadQuery (`cadquery`), Build123d
    (`build123d`), OpenCASCADE (`OCP`), OpenSCAD (`openscad`), Gmsh CLI
    (`gmsh`), CalculiX FEA (`ccx`), MuJoCo, CoACD, KiCad (`kicad-cli`,
    `kiutils`, `skidl`, `kinparse`), Ngspice (`ngspice`), Blender (`blender`),
    PyVista, and Trimesh/Manifold3D.

    Args:
      force_refresh: Whether to bypass cached probe state.
      fast_check: When True on a cold cache miss, skips Blender live Python
        render-engine enumeration in favor of `--version` only.

    Returns:
      Structured capability dictionary listing installed binaries and modules.
    """
    return session.os_cad_capabilities_audit(
        force_refresh=force_refresh,
        fast_check=fast_check,
    )

  def freecad_execute_python(
      python_code: str = "",
      output_step_name: str = "model.step",
      output_fcstd_name: str = "model.FCStd",
      render_views: bool = True,
      output_fcstd_path: str = "",
      output_step_path: str = "",
      output_stl_path: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      script_path: str = "",
      working_dir: str = "",
      timeout_s: float | None = None,
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Executes headless FreeCAD Python (`Part`/`PartDesign`/`Sketcher`) and exports B-Rep CAD.

    Saves native `.FCStd` + ISO-10303 `.STEP` + `.STL`, extracts exact
    OpenCASCADE
    `Shape.Volume`, `Area`, `CenterOfMass`, `BoundBox`, and solid/face/edge
    topology
    counts, and renders a 4-angle orthographic + isometric PNG inspection sheet.

    Args:
      python_code: FreeCAD Python script (`doc`, `FreeCAD`, `Part`, `Vector`,
        and `work_dir` are pre-populated; assign `result` or `shape` or add
        `Part::Feature` objects to `doc`). May be empty when using
        `script_path`, polling `job_id`, or cancelling `cancel_job_id`.
      output_step_name: Filename for the exported ISO-10303 `.STEP` solid.
      output_fcstd_name: Filename for the native parametric `.FCStd` document.
      render_views: Whether to render a multi-angle PNG inspection sheet.
      output_fcstd_path: Optional explicit `.FCStd` output path.
      output_step_path: Optional explicit `.STEP` output path.
      output_stl_path: Optional explicit `.STL` output path.
      enclosure_solid_indices: Optional solid index list/CSV defining outer
        enclosure solids for containment verification on multi-solid exports.
      script_path: Workspace `.py` script path (alternative to `python_code`).
      working_dir: Working directory for FreeCAD execution (defaults to script
        dir).
      timeout_s: Optional execution timeout in seconds (default 600s watchdog).
      job_id: Optional async job ID returned by a prior `in_progress` handoff to
        poll progress or fetch the completed result.
      cancel_job_id: Optional async job ID to cancel and reap its FreeCAD
        subprocess cleanly.
      sync_wait_s: Optional synchronous wait window in seconds before handing a
        longer-running FreeCAD script off to `in_progress` + `job_id` polling
        (caller values capped at `60s`; defaults to `45s`).

    Returns:
      Dictionary with `.FCStd`/`.STEP`/`.STL` paths, OpenCASCADE B-Rep
      metrology,
      and `multiview_6angle_png` / `viewport_png` paths, or non-error
      `in_progress` with `job_id`.
    """
    return session.freecad_execute_python(
        python_code=python_code,
        output_step_name=output_step_name,
        output_fcstd_name=output_fcstd_name,
        render_views=render_views,
        output_fcstd_path=output_fcstd_path,
        output_step_path=output_step_path,
        output_stl_path=output_stl_path,
        enclosure_solid_indices=enclosure_solid_indices,
        script_path=script_path,
        working_dir=working_dir,
        timeout_s=timeout_s,
        job_id=job_id,
        cancel_job_id=cancel_job_id,
        sync_wait_s=sync_wait_s,
    )

  def cadquery_or_build123d_execute(
      python_code: str = "",
      engine: str = "auto",
      export_step_name: str = "cq_model.step",
      output_step_path: str = "",
      output_stl_path: str = "",
      reference_stl_path: str = "",
      inspect_context_path: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      run_physics_check: bool = False,
      physics_fixed_solid_indices: str = "0",
      physics_gravity: str = "0,0,-9.81",
      physics_duration_s: float = 0.4,
      render_views: bool | None = None,
      return_inline_images: bool = True,
      export_stl: bool | None = None,
      stl_deflection: float | None = None,
      contact_tolerance_mm3: float = 0.0,
      ignore_nominal_bearing_contact: bool = False,
      declared_interferences_json: str = "",
      enclosure_solid_indices: Sequence[int] | str | None = None,
      expected_parts: Sequence[str] | str | None = None,
      export_per_solid_stls: bool = False,
      run_interference_audit: bool = True,
      persist_script_path: str = "",
      save_script: bool = False,
      skip_export: bool = False,
      preserve_step_colors: bool = True,
      script_path: str = "",
      working_dir: str = "",
      extra_pythonpath: Sequence[str] | str | None = None,
      timeout_s: float | None = None,
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs parametric `cadquery` or `build123d` scripts and exports `.STEP`/`.STL`/`.SVG`/`.PNG`.

    Args:
      python_code: Script assigning `result`/`part`/`model` (build123d or
        cadquery). May be empty when using `script_path`, polling `job_id`, or
        cancelling `cancel_job_id`. For read-only STEP queries, pass
        `skip_export=True` and use `gemcad_load_step_cached(path)` /
        `gemcad_exact_clearance(path)`.
      engine: `'auto'`, `'cadquery'`, or `'build123d'`.
      export_step_name: Output `.STEP` filename.
      output_step_path: Optional explicit output `.STEP` path.
      output_stl_path: Optional explicit output `.STL` path.
      reference_stl_path: Optional reference `.STL` for surface comparison.
      inspect_context_path: Optional `.PDF`/`.STL`/`.STEP` path to inspect.
      section_plane: Optional cross-section plane (`'xz'`, `'yz'`, `'xy'`,
        `'quarter'`).
      section_offset_mm: Section offset in mm from bbox center.
      run_physics_check: Run MuJoCo rigid-body gravity retention check.
      physics_fixed_solid_indices: Fixed solid indices (`'0'` or `'largest'`).
      physics_gravity: Gravity vector in m/s^2 (`'0,0,-9.81'`).
      physics_duration_s: MuJoCo duration in seconds.
      render_views: Render 2x2 orthographic + isometric PNG contact sheet and
        SVG previews (defaults to `False` when `export_stl=False`, else `True`).
      return_inline_images: When True (default), the MCP server attaches
        rendered 2x2 contact sheets (`viewport_png`, and `section_cut_png` when
        `section_plane` is set) inline as MCP `ImageContent`. Set False to
        suppress inline image blocks.
      export_stl: Explicitly enable/skip `.STL` export.
      stl_deflection: Optional global linear `.STL` deflection in mm.
      contact_tolerance_mm3: Overlap volume threshold (mm^3) for nominal
        contact.
      ignore_nominal_bearing_contact: Classify `< 1.0 mm^3` bearing contact as
        nominal.
      declared_interferences_json: JSON list of intentional press-fit pairs
        `[{"solids":[i,j],"max_penetration_mm":0.03}]`.
      enclosure_solid_indices: Optional solid indices for containment audit.
      expected_parts: Optional expected part names manifest.
      export_per_solid_stls: Export per-solid `<stem>_solid_<idx>.stl` files.
      run_interference_audit: Run OpenCASCADE interference + contact graph
        audit.
      persist_script_path: Optional path to save `python_code`.
      save_script: Save `python_code` alongside `.STEP` as `<stem>.py`.
      skip_export: Skip `.STEP`/`.STL`/`.SVG` export for read-only inspection.
      preserve_step_colors: Preserve XCAF/STEP solid colors.
      script_path: Workspace `.py` script path (alternative to `python_code`).
      working_dir: Execution working directory (defaults to `script_path` dir).
      extra_pythonpath: Extra module dirs (list or `os.pathsep` string) for
        `sys.path`/`PYTHONPATH`.
      timeout_s: Watchdog budget in seconds. Leave unset (default `240s`
        watchdog + automatic `45s` non-error `in_progress` handoff with live
        CPU/I/O liveness) — do NOT pass small `timeout_s` (`<= 45s`) on STEP
        loads or booleans. Pass a larger `timeout_s` when polling `job_id` to
        extend an actively computing job's deadline.
      job_id: Optional async job ID returned by a prior `in_progress` handoff to
        poll live phase, `liveness`/`process_working`, and `remaining_s` (or
        extend `timeout_s`) or fetch the completed result.
      cancel_job_id: Optional async job ID to cancel and reap.
      sync_wait_s: Optional sync wait window before handing off to `in_progress`
        with `job_id` (caller values capped at `60s`; default `45s`, scales
        below shorter `timeout_s` so async handoff stays active).

    Returns:
      Dict with exported paths, renders, `joint_constraint_summary`, and OCP
      B-Rep metrology (`assembly_interference_audit`).
    """
    return session.cadquery_or_build123d_execute(
        python_code=python_code,
        engine=engine,
        export_step_name=export_step_name,
        output_step_path=output_step_path,
        output_stl_path=output_stl_path,
        reference_stl_path=reference_stl_path,
        inspect_context_path=inspect_context_path,
        section_plane=section_plane,
        section_offset_mm=section_offset_mm,
        run_physics_check=run_physics_check,
        physics_fixed_solid_indices=physics_fixed_solid_indices,
        physics_gravity=physics_gravity,
        physics_duration_s=physics_duration_s,
        render_views=render_views,
        return_inline_images=return_inline_images,
        export_stl=export_stl,
        stl_deflection=stl_deflection,
        contact_tolerance_mm3=contact_tolerance_mm3,
        ignore_nominal_bearing_contact=ignore_nominal_bearing_contact,
        declared_interferences_json=declared_interferences_json,
        enclosure_solid_indices=enclosure_solid_indices,
        expected_parts=expected_parts,
        export_per_solid_stls=export_per_solid_stls,
        run_interference_audit=run_interference_audit,
        persist_script_path=persist_script_path,
        save_script=save_script,
        skip_export=skip_export,
        preserve_step_colors=preserve_step_colors,
        script_path=script_path,
        working_dir=working_dir,
        extra_pythonpath=extra_pythonpath,
        timeout_s=timeout_s,
        job_id=job_id,
        cancel_job_id=cancel_job_id,
        sync_wait_s=sync_wait_s,
    )

  def openscad_build_and_render(
      scad_code: str = "",
      output_stl_name: str = "scad_model.stl",
      output_stl_path: str = "",
      output_png_path: str = "",
      scad_path: str = "",
      working_dir: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Compiles parametric OpenSCAD (`.scad`) into a watertight `.STL` mesh and 4-angle PNG sheet.

    Args:
      scad_code: Inline OpenSCAD source (alternative to `scad_path`).
      output_stl_name: Filename for the compiled `.STL` mesh.
      output_stl_path: Optional explicit `.STL` output path.
      output_png_path: Optional explicit `.PNG` output path.
      scad_path: Workspace `.scad` path run in-place (preserves
        `use`/`include`).
      working_dir: Execution working directory (defaults to `scad_path` dir).
      timeout_s: Optional execution timeout in seconds (leave unset for no
        artificial tool cutoff).

    Returns:
      Dictionary with `.SCAD`, `.STL`, 4-angle `.PNG` paths, and watertight mesh
      volume, surface area, and bounding box telemetry.
    """
    return session.openscad_build_and_render(
        scad_code=scad_code,
        output_stl_name=output_stl_name,
        output_stl_path=output_stl_path,
        output_png_path=output_png_path,
        scad_path=scad_path,
        working_dir=working_dir,
        timeout_s=timeout_s,
    )

  def calculix_gmsh_run_fea(
      step_file_path: str = "",
      study_type: str = "static",
      mesh_size_mm: float = 2.0,
      youngs_modulus_mpa: float = 68900.0,
      poissons_ratio: float = 0.33,
      density_kg_m3: float = 2700.0,
      fixed_bbox_face: str = "z_min",
      load_bbox_face: str = "z_max",
      total_force_n: float | None = None,
      delta_t_celsius: float = 0.0,
      load_dof: int = 0,
      heat_power_w: float | None = None,
      sink_temp_c: float = 25.0,
      thermal_conductivity_w_mk: float = 167.0,
      convection_h_w_m2k: float | None = None,
      ambient_temp_c: float | None = None,
      fixed_region_bbox: Sequence[float] | None = None,
      load_region_bbox: Sequence[float] | None = None,
      yield_strength_mpa: float | None = None,
      timeout_s: float | None = None,
      custom_inp_path: str = "",
      custom_inp_content: str = "",
      job_id: str = "",
      cancel_job_id: str = "",
      sync_wait_s: float | None = None,
  ) -> dict[str, Any]:
    """Meshes a 3D `.STEP` solid with Gmsh or solves a custom `.inp` deck directly in CalculiX (`ccx`).

    Args:
      step_file_path: Path to `.STEP` file (or `.inp` file for direct `ccx`
        passthrough; if empty and no custom `.inp` is provided, uses the active
        session STEP file).
      study_type: `'static'`, `'modal'` (`'frequency'`), `'buckling'`
        (`'buckle'`), `'thermal'` (`'heat_transfer'`), or `'custom'`.
      mesh_size_mm: Target 3D tetrahedral mesh size in mm.
      youngs_modulus_mpa: Young's modulus E in MPa (default 68900 MPa for
        6061-T6 Al).
      poissons_ratio: Poisson's ratio nu (default 0.33).
      density_kg_m3: Density in kg/m^3 (default 2700 kg/m^3).
      fixed_bbox_face: Restrained/heat-sink face (`'x_min'`, `'x_max'`,
        `'y_min'`, `'y_max'`, `'z_min'`, `'z_max'`).
      load_bbox_face: Loaded/heated face (`'x_min'`, `'x_max'`, `'y_min'`,
        `'y_max'`, `'z_min'`, `'z_max'`).
      total_force_n: Applied total force in N (defaults to `500.0` for
        auto-meshed structural studies ONLY; never silently injected for thermal
        or custom `.inp` studies).
      delta_t_celsius: Temperature rise in C relative to reference temperature.
      load_dof: Optional CalculiX force DOF (`1`=X, `2`=Y, `3`=Z, or `0` for
        inward normal).
      heat_power_w: Explicit total heat dissipation in Watts for `'thermal'`
        studies.
      sink_temp_c: Fixed Dirichlet sink temperature in °C on `fixed_bbox_face`
        for `'thermal'` studies (default `25.0` °C).
      thermal_conductivity_w_mk: Isotropic thermal conductivity in `W/(m*K)` for
        `'thermal'` studies (default `167.0` for 6061-T6 Al).
      convection_h_w_m2k: Optional convective heat transfer coefficient `h` in
        `W/(m^2*K)` emitted as CalculiX `*FILM` on exterior non-Dirichlet faces.
      ambient_temp_c: Optional ambient temperature in °C for `*FILM` convection
        (defaults to `sink_temp_c`).
      fixed_region_bbox: Optional 6-float ROI `[min_x, min_y, min_z, max_x,
        max_y, max_z]` (mm) from `gemcad_query_model_db` to restrain specific
        holes or interior faces instead of a global `fixed_bbox_face`.
      load_region_bbox: Optional 6-float ROI `[min_x, min_y, min_z, max_x,
        max_y, max_z]` (mm) from `gemcad_query_model_db` to apply loads on
        non-convex interior faces instead of a global `load_bbox_face`.
      yield_strength_mpa: Optional material yield strength in MPa to compute
        `safety_factor = yield_strength_mpa / von_mises_max_mpa` directly.
      timeout_s: Optional execution timeout in seconds (also extends the live
        deadline when polling `job_id`).
      custom_inp_path: Optional path to a user-authored CalculiX `.inp` deck for
        direct `ccx` execution (multi-material, `*CONTACT PAIR`, `*TIE`,
        `*PRE-TENSION SECTION`, `*INCLUDE`, without requiring `gmsh`).
      custom_inp_content: Optional raw CalculiX `.inp` deck string for direct
        `ccx` execution without requiring `gmsh`.
      job_id: Optional async job ID from a prior `in_progress` response to poll
        live `.sta`/solver progress or collect finished FEA results.
      cancel_job_id: Optional async job ID to cancel and reap its `ccx`/`gmsh`
        process group cleanly.
      sync_wait_s: Optional sync wait window (<=60s, default 45s) before handing
        long solves off to non-error `in_progress` + `job_id` polling.

    Returns:
      Dictionary with `.inp`, `.frd`, `.dat`, `cae_contour_png` paths, and
      solved `von_mises_max_mpa`, `displacement_max_mm`, `safety_factor`,
      `modal_frequencies_hz`, `buckling_factors`, or `temperature_max_c` /
      `temperature_min_c`, or non-error `in_progress` with `job_id` and
      `calculix_progress`.
    """
    return session.calculix_gmsh_run_fea(
        step_file_path=step_file_path,
        study_type=study_type,
        mesh_size_mm=mesh_size_mm,
        youngs_modulus_mpa=youngs_modulus_mpa,
        poissons_ratio=poissons_ratio,
        density_kg_m3=density_kg_m3,
        fixed_bbox_face=fixed_bbox_face,
        load_bbox_face=load_bbox_face,
        total_force_n=total_force_n,
        delta_t_celsius=delta_t_celsius,
        load_dof=load_dof,
        heat_power_w=heat_power_w,
        sink_temp_c=sink_temp_c,
        thermal_conductivity_w_mk=thermal_conductivity_w_mk,
        convection_h_w_m2k=convection_h_w_m2k,
        ambient_temp_c=ambient_temp_c,
        fixed_region_bbox=fixed_region_bbox,
        load_region_bbox=load_region_bbox,
        yield_strength_mpa=yield_strength_mpa,
        timeout_s=timeout_s,
        custom_inp_path=custom_inp_path,
        custom_inp_content=custom_inp_content,
        job_id=job_id,
        cancel_job_id=cancel_job_id,
        sync_wait_s=sync_wait_s,
    )

  def kicad_pcb_and_drc(
      action: str = "create_or_edit",
      pcb_file_path: str = "board.kicad_pcb",
      python_or_sexpr: str = "",
      python_code: str = "",
      script_path: str = "",
      working_dir: str = "",
      sch_file_path: str = "",
      refill_zones: bool = True,
      schematic_parity: bool | None = None,
      write_project_file: bool = False,
      export_step: bool | None = None,
      create_sample_if_missing: bool = False,
      board_width_mm: float = 68.0,
      board_height_mm: float = 44.0,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Edits KiCad `.kicad_pcb` boards, runs PCB DRC / schematic ERC (`kicad-cli`), and exports Gerbers/STEP/3D PNG.

    Scope & limitations: edits `.kicad_pcb` boards (`kiutils`, `kipy` IPC,
    S-expression, or legacy `pcbnew`), runs `kicad-cli pcb drc` and
    `kicad-cli sch erc`, and exports manufacturing/3D outputs; does NOT perform
    full interactive schematic capture.

    Args:
      action: `'inspect'`, `'create_or_edit'`, `'run_drc'` (`'drc'`), `'erc'`
        (`'run_erc'`), `'render_and_export'`, or `'export_manufacturing'`.
      pcb_file_path: Target `.kicad_pcb` path (defaults to `board.kicad_pcb` in
        workspace).
      python_or_sexpr: Either a `(kicad_pcb ...)` S-expression string or a
        `kiutils`/`kipy`/`pcbnew` Python script when `action ==
        'create_or_edit'`.
      python_code: Alias for `python_or_sexpr`.
      script_path: Workspace `.py`/`.kicad_pcb` path for `create_or_edit`.
      working_dir: Working directory for KiCad execution.
      sch_file_path: Schematic `.kicad_sch` path for `action='erc'`.
      refill_zones: Pass `--refill-zones` to `kicad-cli pcb drc` (default True).
      schematic_parity: Pass `--schematic-parity` (`None`=auto when sibling
        `.kicad_sch` exists).
      write_project_file: Merge default rule overrides into `.kicad_pro`
        (default False; preserves existing `.kicad_pro`/`.kicad_dru`).
      export_step: Whether to export ISO-10303 `.STEP` 3D board geometry via
        `kicad-cli pcb export step`.
      create_sample_if_missing: If True and no `.kicad_pcb` exists yet, creates
        a clean 2-layer buck converter PCB template of `board_width_mm` x
        `board_height_mm`.
      board_width_mm: Board outline X width in mm when
        `create_sample_if_missing=True`.
      board_height_mm: Board outline Y height in mm when
        `create_sample_if_missing=True`.
      timeout_s: Optional per-stage execution timeout in seconds (defaults to
        `600.0s`, clamped to `30..1800s`).

    Returns:
      Dictionary with `.kicad_pcb`, `.step`, Gerber, DRC/ERC report, and 3D
      raytraced `viewport_png` paths plus board dimensions and violation counts.
    """
    return session.kicad_pcb_and_drc(
        action=action,
        pcb_file_path=pcb_file_path,
        python_or_sexpr=python_or_sexpr,
        python_code=python_code,
        script_path=script_path,
        working_dir=working_dir,
        sch_file_path=sch_file_path,
        refill_zones=refill_zones,
        schematic_parity=schematic_parity,
        write_project_file=write_project_file,
        export_step=export_step,
        create_sample_if_missing=create_sample_if_missing,
        board_width_mm=board_width_mm,
        board_height_mm=board_height_mm,
        timeout_s=timeout_s,
    )

  def ngspice_run_simulation(
      netlist_cir: str = "",
      netlist_path: str = "",
      working_dir: str = "",
      preserve_netlist: bool | None = None,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs batch Ngspice (`ngspice -b`) circuit simulation (`.tran`, `.ac`, `.dc`, `.op`) and plots waveforms.

    Scope & limitations: runs batch SPICE circuit simulation (`ngspice -b`);
    does NOT perform IC layout DRC/LVS or full-chip EM extraction.

    Args:
      netlist_cir: Inline SPICE netlist (alternative to `netlist_path`).
      netlist_path: Workspace SPICE netlist path run in-place (preserves
        relative `.lib`/`.include`).
      working_dir: Working directory for `ngspice -b` (defaults to netlist dir).
      preserve_netlist: Run netlist unmodified without `.control` injection
        (default True for `netlist_path`).
      timeout_s: Optional execution timeout in seconds (defaults to 120s when
        `None`, configurable via `GEMCAD_NGSPICE_DEFAULT_TIMEOUT_S`, expandable
        when explicitly passed).

    Returns:
      Dictionary with `.cir`, `.raw`, `.log`, `viewport_png` waveform plot path,
      `.meas` values, and summary statistics (min, max, mean, rms, peak_to_peak)
      per vector.
    """
    return session.ngspice_run_simulation(
        netlist_cir=netlist_cir,
        netlist_path=netlist_path,
        working_dir=working_dir,
        preserve_netlist=preserve_netlist,
        timeout_s=timeout_s,
    )

  def blender_studio_render(
      mode: str = "studio_hero",
      input_files_json: str = "",
      python_code: str = "",
      output_png_name: str = "studio_render.png",
      samples: int | None = None,
      resolution_x: int | None = None,
      resolution_y: int | None = None,
      explode_distance_mm: float = 28.0,
      screen_texture_png: str = "",
      section_plane: str = "",
      section_offset_mm: float = 0.0,
      angles: list | str | None = None,  # pylint: disable=g-bare-generic
      views_json: str = "",
      draft: bool = False,
      preserve_step_colors: bool = True,
      output_format: str = "png",
      keyframe_transforms: list | str | None = None,  # pylint: disable=g-bare-generic
      animation_frames: int = 24,
      fps: int = 12,
      background_color: str = "",
      script_path: str = "",
      working_dir: str = "",
      blend_file: str = "",
      save_blend_path: str = "",
      render: bool = True,
      export_path: str = "",
      engine: str = "",
      device: str = "",
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs headless Blender for rendering, `.blend` editing, and 3D export.

    Args:
      mode: `'studio_hero'`, `'exploded'`, `'cutaway'`, or `'custom_script'`.
      input_files_json: JSON list of `.stl`/`.step`/`.obj`/`.glb` paths or part
        spec dicts (`[{"path":...,"material":...,"color":[r,g,b,a]}]`).
      python_code: Optional custom `bpy` script (PBR/lighting helpers
        preloaded).
      output_png_name: Output filename or absolute path.
      samples: Cycles sample count (default 48).
      resolution_x: Width in pixels (default 1280).
      resolution_y: Height in pixels (default 960).
      explode_distance_mm: Per-tier Z explosion spacing in mm.
      screen_texture_png: Optional PNG texture for an emissive LCD plane.
      section_plane: Optional cutaway slice (`'quarter'`, `'xz'`, `'yz'`,
        `'xy'`).
      section_offset_mm: Slice offset in mm from assembly bbox center.
      angles: Optional preset views (`'hero'`, `'iso'`, `'front'`, `'top'`,
        `'side'`) or `[az_deg, el_deg]` pairs rendered in one Blender process.
      views_json: JSON list of camera presets or `{name, az_deg, el_deg}` specs
        rendered in one Blender process.
      draft: Fast preview pass (`640x480`, `<=32` samples) for layout checks.
      preserve_step_colors: Preserve XCAF/STEP per-solid RGB colors.
      output_format: `'png'`, `'gif'`, or `'mp4'`.
      keyframe_transforms: Optional per-frame transform dicts for animations.
      animation_frames: Frame count for `'gif'`/`'mp4'` (default 24).
      fps: Frame rate for `'gif'`/`'mp4'` (default 12).
      background_color: `'studio'`, `'white'`, or `#RRGGBB`.
      script_path: Workspace `.py` Blender script path (alternative to
        `python_code`).
      working_dir: Working directory for Blender execution.
      blend_file: Optional existing `.blend` scene to open instead of a blank
        scene for iterative editing, rendering, or export.
      save_blend_path: Optional output `.blend` path (packs external images via
        `pack_all()`; defaults to session scratch).
      render: When False, skips rendering PNG/GIF/MP4 output for fast
        edit/inspect/export turns.
      export_path: Optional output 3D file path (`.glb`, `.gltf`, `.stl`,
        `.obj`, `.fbx`, `.usd`, `.usdc`, `.usda`).
      engine: Render engine (`'CYCLES'`, `'EEVEE'`, `'WORKBENCH'`; default
        `'CYCLES'`).
      device: Cycles compute device (`'cpu'`, `'auto'`, or `'gpu'`; default
        `'cpu'`).
      timeout_s: Render timeout in seconds.

    Returns:
      Dict with `output_png_path`, `rendered_views`, `viewport_png`,
      `blend_path`, `input_blend_path`, `exported_model_path`, `rendered`,
      `scene_summary`, and render telemetry.
    """
    return session.blender_studio_render(
        mode=mode,
        input_files_json=input_files_json,
        python_code=python_code,
        output_png_name=output_png_name,
        samples=samples,
        resolution_x=resolution_x,
        resolution_y=resolution_y,
        explode_distance_mm=explode_distance_mm,
        screen_texture_png=screen_texture_png,
        section_plane=section_plane,
        section_offset_mm=section_offset_mm,
        angles=angles,
        views_json=views_json,
        draft=draft,
        preserve_step_colors=preserve_step_colors,
        output_format=output_format,
        keyframe_transforms=keyframe_transforms,
        animation_frames=animation_frames,
        fps=fps,
        background_color=background_color,
        script_path=script_path,
        working_dir=working_dir,
        blend_file=blend_file,
        save_blend_path=save_blend_path,
        render=render,
        export_path=export_path,
        engine=engine,
        device=device,
        timeout_s=timeout_s,
    )

  def cots_search_and_fetch_part(
      query: str = "",
      catalog: str = "auto",
      action: str = "search_and_fetch",
      part_number: str = "",
      parameters_json: str = "",
      output_dir: str = "",
      export_formats: str = "step,stl,datasheet,footprint",
      render_preview: bool = True,
      batch_parts: list | None = None,  # pylint: disable=g-bare-generic
      queries: list | None = None,  # pylint: disable=g-bare-generic
      require_3d_geometry: bool | None = None,
      timeout_s: float | None = None,
      local_step_path: str = "",
      local_datasheet_path: str = "",
  ) -> dict[str, Any]:
    """Searches kosher COTS libraries and builds/ingests 3D CAD (.STEP/.STL), KiCad footprints & datasheets.

    Supports GemCAD's 4-pillar architecture: `maker_cots` (built-in Apache-2.0
    robotics/maker parts), `iso_standards` (ISO/DIN/ASME/JEDEC parametric
    B-Rep),
    `local_libraries` (installed KiCad/FreeCAD libs), `kicad_3d`, `adafruit`,
    `sparkfun`, `freecad_library`, user-configured official APIs (`digikey`,
    `mouser`, `nexar_octopart`), official web URL guidance, and `local_ingest`.

    Args:
      query: Natural-language search query, MPN, or standard designation (e.g.
        `'M3x10 socket head cap screw'`, `'SG90 servo'`, `'Raspberry Pi 5'`,
        `'608-2RS bearing'`, `'STM32G431 QFN-48'`, `'NEMA 17'`).
      catalog: `'auto'` or one of `'maker_cots'`, `'iso_standards'` (alias
        `'mcmaster'`), `'misumi'`, `'8020_openbuilds'`, `'sdpsi_khk'`,
        `'thorlabs'`, `'digikey'`, `'mouser'`, `'nexar_octopart'`,
        `'local_libraries'`, `'kicad_3d'`, `'adafruit'`, `'sparkfun'`,
        `'freecad_library'`, `'local_ingest'`.
      action: `'list_catalogs'`, `'search'`, `'search_and_fetch'` (`'fetch'`),
        or `'ingest_local'`.
      part_number: Optional explicit standard designation or MPN override.
      parameters_json: Optional JSON dict of parametric overrides (e.g.
        `'{"size": "M4-0.7", "length_mm": 16.0, "module": 1.5, "teeth": 24}'`).
      output_dir: Destination folder for CAD, footprint, and datasheet files;
        defaults to the session scratch workspace.
      export_formats: Comma-separated output formats
        (`'step,stl,datasheet,footprint'`).
      render_preview: Whether to render a 4-view orthographic + isometric PNG
        inspection sheet (`viewport_png`).
      batch_parts: Optional list of part request dicts fetched concurrently in a
        single MCP tool call (`[{"query": "M3x8 SHCS"}, {"query": "SG90"}]`).
      queries: Optional list of query strings fetched concurrently in batch
        mode.
      require_3d_geometry: Optional override controlling whether missing
        `build123d` returns `status="needs_setup"` (`True`) or returns catalog
        metadata/specs/datasheets with `status="ok"` (`False`). Defaults to
        inferring from `export_formats` (`step`/`stl`).
      timeout_s: Optional geometry build timeout in seconds.
      local_step_path: Optional local `.step`/`.stp`/`.stl` path for
        `action='ingest_local'`.
      local_datasheet_path: Optional local `.pdf` datasheet path for
        `action='ingest_local'`.

    Returns:
      Structured dictionary with matched candidates, generated/ingested `.step`,
      `.stl`, `.kicad_mod`, `_datasheet.pdf`, `_datasheet.json`,
      `_datasheet.md`,
      `viewport_png`, OpenCASCADE B-Rep metrology, official web URLs, and
      `mating_and_integration_specs`.
    """
    return session.cots_search_and_fetch_part(
        query=query,
        catalog=catalog,
        action=action,
        part_number=part_number,
        parameters_json=parameters_json,
        output_dir=output_dir,
        export_formats=export_formats,
        render_preview=render_preview,
        batch_parts=batch_parts,
        queries=queries,
        require_3d_geometry=require_3d_geometry,
        timeout_s=timeout_s,
        local_step_path=local_step_path,
        local_datasheet_path=local_datasheet_path,
    )

  tool_methods: list[Callable[..., Any]] = [
      os_cad_capabilities_audit,
      freecad_execute_python,
      cadquery_or_build123d_execute,
      openscad_build_and_render,
      calculix_gmsh_run_fea,
      kicad_pcb_and_drc,
      ngspice_run_simulation,
      blender_studio_render,
      cots_search_and_fetch_part,
  ]
  logging.info(
      "Registered %d stateful open-source CAD/ECAD/CAE tools.",
      len(tool_methods),
  )
  spec_cls = (
      types.CustomizationSpec
      if types is not None and hasattr(types, "CustomizationSpec")
      else _FallbackCustomizationSpec
  )
  return spec_cls(
      provider_name="opensource_cad",
      tools=tool_methods,
      strict_argument_validation=False,
      function_call_timeout_seconds=_resolve_function_call_timeout_seconds(
          3600
      ),
  )


_DEFAULT_GLOBAL_SESSION: OpenSourceCadStatefulSession | None = None


def get_default_session() -> OpenSourceCadStatefulSession:
  global _DEFAULT_GLOBAL_SESSION
  if _DEFAULT_GLOBAL_SESSION is None:
    _DEFAULT_GLOBAL_SESSION = OpenSourceCadStatefulSession()
  return _DEFAULT_GLOBAL_SESSION


def os_cad_capabilities_audit(
    force_refresh: bool = False, **kwargs: Any
) -> dict[str, Any]:
  return get_default_session().os_cad_capabilities_audit(
      force_refresh=force_refresh, **kwargs
  )


def freecad_execute_python(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().freecad_execute_python(*args, **kwargs)


def cadquery_or_build123d_execute(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().cadquery_or_build123d_execute(*args, **kwargs)


def mujoco_assembly_physics_check(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().mujoco_assembly_physics_check(*args, **kwargs)


def openscad_build_and_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().openscad_build_and_render(*args, **kwargs)


def calculix_gmsh_run_fea(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().calculix_gmsh_run_fea(*args, **kwargs)


def kicad_pcb_and_drc(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().kicad_pcb_and_drc(*args, **kwargs)


def ngspice_run_simulation(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().ngspice_run_simulation(*args, **kwargs)


def blender_studio_render(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().blender_studio_render(*args, **kwargs)


def cots_search_and_fetch_part(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().cots_search_and_fetch_part(*args, **kwargs)


def compare_brep_to_mesh(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return get_default_session().compare_brep_to_mesh(*args, **kwargs)


def inspect_drawing_or_mesh_context(
    *args: Any, **kwargs: Any
) -> dict[str, Any]:
  return get_default_session().inspect_drawing_or_mesh_context(*args, **kwargs)


# Backward-compatible re-exports of COTS subsystem symbols from
# `opensource_cots.py`.
urllib = _opensource_cots.urllib
COTS_CATALOG_REGISTRY = _opensource_cots.COTS_CATALOG_REGISTRY
_REMOTE_REPO_TREE_CACHE = _opensource_cots.REMOTE_REPO_TREE_CACHE
_enrich_ecad_via_official_api = _opensource_cots.enrich_ecad_via_official_api
_execute_cots_search_and_fetch = _opensource_cots.execute_cots_search_and_fetch
_fetch_github_cad_tree = _opensource_cots.fetch_github_cad_tree
_fetch_kicad_matching_paths = _opensource_cots.fetch_kicad_matching_paths
_http_get_json_cots = _opensource_cots.http_get_json_cots
_infer_ecad_jedec_package_spec = _opensource_cots.infer_ecad_jedec_package_spec
_parse_cots_query_spec = _opensource_cots.parse_cots_query_spec
_query_official_distributor_apis = (
    _opensource_cots.query_official_distributor_apis
)
_search_local_cad_libraries = _opensource_cots.search_local_cad_libraries
_search_remote_cad_repo = _opensource_cots.search_remote_cad_repo
_synthesize_jedec_kicad_mod = _opensource_cots.synthesize_jedec_kicad_mod
_write_cots_datasheets_and_payload = (
    _opensource_cots.write_cots_datasheets_and_payload
)
