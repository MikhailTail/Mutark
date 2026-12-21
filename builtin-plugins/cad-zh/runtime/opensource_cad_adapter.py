"""Zero-license Open-Source CAD, ECAD, and CAE/FEA adapter for GemCAD.

Wraps `tool_harness/opensource_cad_tools.py` (`OpenSourceCadStatefulSession`)
behind the `registry.EngineeringAdapter` protocol so interactive Antigravity sessions
and automated evaluation harnesses share a zero-drift, zero-FlexLM-seat tool
suite across Linux Cloudtops, XBox Debian/Emerald containers, and Windows hosts:
  - `os_cad_capabilities_audit`
  - `freecad_execute_python`
  - `cadquery_or_build123d_execute`
  - `openscad_build_and_render`
  - `calculix_gmsh_run_fea`
  - `kicad_pcb_and_drc`
  - `ngspice_run_simulation`
"""

from __future__ import annotations

import codecs
from collections.abc import Callable, Iterator, Mapping, Sequence
import configparser
import contextlib
import dataclasses
import datetime
import errno
import hashlib
import heapq
import html.parser
import importlib
import importlib.util
import json
import logging
import math
import os
import pathlib
import platform as py_platform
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
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import blender_mcp_bridge
import registry
import solidcraft_bridge
from cad_checks import occt_env
from cad_checks import script_preflight
from tool_harness import opensource_cad_tools as _static_os_tools

classify_import_error_dependency = occt_env.classify_import_error_dependency

ADAPTER_NAME = "opensource"
ADAPTER_DISPLAY_NAME = (
    "Open-Source CAD/ECAD/CAE/Studio (FreeCAD + CadQuery/Build123d + OpenSCAD +"
    " CalculiX/Gmsh + KiCad/Ngspice + Blender Cycles)"
)
DEFAULT_IDLE_RELEASE_S = 600.0
DEFAULT_SETUP_TIMEOUT_S = 600.0
DEFAULT_PY_VENV_SETUP_TIMEOUT_S = 240.0
# Keep 180s headroom below `HEAVY_MCP_TOOL_WATCHDOG_TIMEOUT_S` (900s) for
# preflight, venv creation, teardown, and post-setup capability audit.
DEFAULT_PY_VENV_MAX_ACTIVE_TIMEOUT_S = 720.0
DEFAULT_PIP_ACTIVE_EXTENSION_STEP_S = 60.0
_MIN_ACTIVE_EXTENSION_IO_DELTA_BYTES = 65_536
_MIN_ACTIVE_EXTENSION_CPU_DELTA_S = 0.25
_CAD_WHEEL_MIN_PYTHON: tuple[int, int] = (3, 10)
_CAD_WHEEL_MAX_PYTHON: tuple[int, int] = (3, 13)
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_VALID_BACKENDS: frozenset[str] = frozenset({"local", "cloudtop", "xbox"})
_PIP_BOILERPLATE_SUBSTRINGS: tuple[str, ...] = (
    "getting requirements to build wheel",
    "installing build dependencies",
    "preparing metadata (pyproject.toml)",
)
_INSTALLER_ERROR_TOKENS: tuple[str, ...] = (
    "error:",
    "ensurepip",
    "python3-venv",
    "no solution found",
    "could not find a version",
    "no matching distribution",
    "failed to fetch",
    "timed out",
    "certificate",
    "ssl",
    "abi",
    "wheel",
    "╰─▶",
    "× ",
)


_CORRUPT_WHEEL_RE = re.compile(
    r"(?:wheel\b[^\n]*\bis invalid|badzipfile|file is not a zip file"
    r"|corrupt(?:ed)?\s+wheel|hashes?\s+do\s+not\s+match"
    r"|do\s+not\s+match\s+the\s+hashes|hash\s+mismatch)",
    re.IGNORECASE,
)


def _is_corrupt_wheel_error(stderr: str, stdout: str = "") -> bool:
  """Returns True when pip/uv output indicates a corrupt cached wheel."""
  return bool(_CORRUPT_WHEEL_RE.search(f"{stderr}\n{stdout}"))


def _classify_pip_install_error(
    stderr: str, stdout: str = ""
) -> tuple[str, str]:
  """Classifies pip/venv failure output into a bounded error code and summary."""
  combined = "\n".join(part for part in (stderr, stdout) if part).strip()
  low = combined.lower()
  if (
      "ensurepip" in low
      or "python3-venv" in low
      or "no module named pip" in low
  ):
    code = "pip_ensurepip_failed"
  elif (
      "certificate_verify_failed" in low
      or "certificate verify failed" in low
      or "sslerror" in low
      or "ssl:" in low
      or "tlsv1" in low
  ):
    code = "pip_ssl_error"
  elif (
      "connectionerror" in low
      or "newconnectionerror" in low
      or "failed to establish a new connection" in low
      or "temporary failure in name resolution" in low
      or "name or service not known" in low
      or "nodename nor servname" in low
      or "getaddrinfo failed" in low
      or "connection refused" in low
      or "connection reset" in low
      or "network is unreachable" in low
      or "winerror 10054" in low
      or "winerror 10060" in low
      or "winerror 10061" in low
      or "proxyerror" in low
      or "read timed out" in low
      or "the read operation timed out" in low
      or "urlopen error timed out" in low
      or low == "timed out"
      or "timeouterror: timed out" in low
      or "readtimeouterror" in low
      or "connectionreseterror" in low
      or "remotedisconnected" in low
      or "protocolerror" in low
      or "failed to fetch" in low
      or "could not connect" in low
  ):
    code = "pip_network_error"
  elif (
      "permission denied" in low
      or "access is denied" in low
      or "winerror 5" in low
      or "winerror 32" in low
      or "operation not permitted" in low
  ):
    code = "pip_permission_error"
  elif (
      "no matching distribution" in low
      or "could not find a version" in low
      or "no solution found" in low
      or "failed building wheel" in low
      or "microsoft visual c++" in low
      or "is not a supported wheel" in low
      or "requires a different python" in low
  ):
    code = "pip_no_matching_wheel"
  elif (
      "hashes do not match" in low
      or "do not match the hashes" in low
      or "threw a hash" in low
      or "hash mismatch" in low
      or "sha256_mismatch:" in low
  ):
    code = "pip_hash_mismatch"
  elif "no space left on device" in low:
    code = "disk_full"
  elif _is_corrupt_wheel_error(stderr, stdout):
    code = "pip_corrupt_wheel"
  else:
    code = "pip_install_failed"

  lines = [ln.strip() for ln in combined.splitlines() if ln.strip()]
  priority = [
      ln
      for ln in lines
      if any(tok in ln.lower() for tok in _INSTALLER_ERROR_TOKENS)
  ]
  non_boilerplate = [
      ln
      for ln in priority
      if not any(bp in ln.lower() for bp in _PIP_BOILERPLATE_SUBSTRINGS)
  ]
  selected_priority = non_boilerplate or priority
  chosen: list[str] = []
  for ln in (selected_priority[-3:] if selected_priority else lines[-2:]):
    if ln not in chosen:
      chosen.append(ln)
  summary = " | ".join(chosen)
  if len(summary) > 400:
    summary = summary[:397] + "..."
  return code, summary


def _is_external_mode() -> bool:
  """Delegates to `registry.is_external_mode()`."""
  return registry.is_external_mode()


def _mkdir_owner_only(path: str, *, allow_fallback: bool = True) -> str:
  """Creates and verifies an owner-only (`0700`) non-symlink directory."""
  return registry.ensure_owner_only_dir(
      path,
      fallback_prefix="gemcad_opensource_sessions_",
      allow_fallback=allow_fallback,
  )


def _is_inside_plugin_root(candidate: str) -> bool:
  """Returns True when `candidate` equals or resides inside `PLUGIN_ROOT`."""
  cand_norm = os.path.normcase(os.path.realpath(candidate))
  for root_env in ("PLUGIN_ROOT", "GEMCAD_PLUGIN_ROOT"):
    root_val = os.environ.get(root_env, "").strip()
    if not root_val:
      continue
    root_norm = os.path.normcase(os.path.realpath(os.path.expanduser(root_val)))
    try:
      if os.path.commonpath([cand_norm, root_norm]) == root_norm:
        return True
    except ValueError:
      continue
  return False


def _resolve_explicit_data_dir() -> str:
  """Returns the first configured plugin data dir strictly outside `PLUGIN_ROOT`."""
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw = os.environ.get(env_key, "").strip()
    if not raw:
      continue
    expanded = os.path.abspath(os.path.expanduser(raw))
    if not _is_inside_plugin_root(expanded):
      return expanded
  return ""


def resolve_persistent_sessions_root() -> str:
  """Returns a deterministic owner-only (`0700`) per-user session directory root.

  Honors `GEMCAD_OPENSOURCE_SESSIONS_DIR` first, then `GEMCAD_DATA_DIR` (or
  `ANTIGRAVITY_PLUGIN_DATA` / `PLUGIN_DATA`, skipping any path inside
  `PLUGIN_ROOT` / `GEMCAD_PLUGIN_ROOT`) under `<data_dir>/sessions`, isolates
  under `TEST_TMPDIR` during unit tests when no explicit data dir is set, and
  defaults to `~/.cache/gemcad/sessions` (falling back to
  `/tmp/gemcad_opensource_sessions_<uid>` only if `~/.cache` is unwritable)
  so CAD/STL session artifacts survive MCP server restarts and host reboots.
  """
  explicit_dir = os.environ.get("GEMCAD_OPENSOURCE_SESSIONS_DIR", "").strip()
  if explicit_dir:
    resolved = os.path.abspath(os.path.expanduser(explicit_dir))
    return _mkdir_owner_only(resolved)

  data_dir = _resolve_explicit_data_dir()
  if data_dir:
    return _mkdir_owner_only(os.path.join(data_dir, "sessions"))

  uid_raw = (
      str(os.getuid())
      if hasattr(os, "getuid")
      else (os.environ.get("USERNAME") or os.environ.get("USER") or "default")
  )
  uid_tag = _SAFE_ID_RE.sub("_", uid_raw).strip("_") or "default"
  test_tmpdir = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmpdir:
    root = os.path.abspath(
        os.path.join(test_tmpdir, f"gemcad_opensource_sessions_{uid_tag}")
    )
    return _mkdir_owner_only(root)

  cache_sessions = os.path.abspath(
      os.path.join(os.path.expanduser("~"), ".cache", "gemcad", "sessions")
  )
  try:
    _mkdir_owner_only(cache_sessions, allow_fallback=False)
    if os.access(cache_sessions, os.W_OK):
      return cache_sessions
  except OSError:
    pass

  if os.name != "nt" and os.path.isdir("/tmp"):
    base_dir = "/tmp"
  else:
    base_dir = tempfile.gettempdir()

  root = os.path.abspath(
      os.path.join(base_dir, f"gemcad_opensource_sessions_{uid_tag}")
  )
  return _mkdir_owner_only(root)


def _unbiased_working_clock_s() -> float:
  """Returns monotonic seconds excluding Windows sleep/hibernate time."""
  if os.name == "nt":
    try:
      import ctypes  # pylint: disable=g-import-not-at-top

      ticks = ctypes.c_uint64(0)
      if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
          ctypes.byref(ticks)
      ):
        return float(ticks.value) / 10_000_000.0
    except (AttributeError, OSError):
      pass
  return time.monotonic()


@dataclasses.dataclass
class _ManagedOpenSourceSession:
  """Per-conversation stateful open-source CAD session tracked by the adapter."""

  conversation_id: str
  backend: str
  session: Any
  last_used_monotonic: float
  idle_auto_released: bool = False
  in_flight_calls: int = 0
  _in_flight_lock: threading.Lock = dataclasses.field(
      default_factory=threading.Lock, repr=False, compare=False
  )

  @contextlib.contextmanager
  def track_in_flight(self) -> Iterator[None]:
    """Marks a tool invocation active so idle reaping cannot close it mid-call."""
    with self._in_flight_lock:
      self.in_flight_calls += 1
      self.last_used_monotonic = _unbiased_working_clock_s()
      self.idle_auto_released = False
    try:
      yield
    finally:
      with self._in_flight_lock:
        self.last_used_monotonic = _unbiased_working_clock_s()
        self.in_flight_calls = max(0, self.in_flight_calls - 1)

  def try_reap_if_idle(
      self,
      *,
      idle_release_s: float,
      close_fn: Callable[[], None],
  ) -> bool:
    """Atomically checks idle/in-flight state under lock and closes if idle."""
    with self._in_flight_lock:
      if self.in_flight_calls > 0 or self.idle_auto_released:
        return False
      if (
          _unbiased_working_clock_s() - self.last_used_monotonic
      ) < idle_release_s:
        return False
      close_fn()
      self.idle_auto_released = True
      return True


def _has_passwordless_sudo() -> bool:
  """Returns True when running as root or non-interactive `sudo -n apt-get` succeeds."""
  if os.name == "nt":
    return False
  if hasattr(os, "geteuid") and os.geteuid() == 0:
    return True
  sudo_bin = solidcraft_bridge.safe_which("sudo", which_fn=shutil.which)
  if not sudo_bin:
    return False
  try:
    proc = subprocess.run(
        [sudo_bin, "-n", "apt-get", "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
    )
    return proc.returncode == 0
  except (OSError, subprocess.SubprocessError):
    return False


_PINNED_PIP_VERSION = "26.3.1"
_PINNED_PIP_SPEC = f"pip=={_PINNED_PIP_VERSION}"

# Exact PyPI versions verified compatible with Python 3.10-3.13 (core + 11/12
# extended; `cadquery==2.8.0` is PEP 508 marker-gated to Python >=3.11) and
# `cadquery-ocp==7.9.3.1.1` across Windows, macOS, and Linux.
_PERMISSIVE_CORE_PIP_PACKAGES: tuple[str, ...] = (
    "build123d==0.12.0",
    "cadquery-ocp==7.9.3.1.1",
    "ezdxf==1.4.4",
    "trimesh==5.1.1",
    "manifold3d==3.5.4",
    "numpy==2.2.6",
    "scipy==1.15.3",
    "matplotlib==3.10.9",
    "shapely==2.1.2",
)

_PERMISSIVE_EXTENDED_PIP_PACKAGES: tuple[str, ...] = (
    *_PERMISSIVE_CORE_PIP_PACKAGES,
    "cadquery==2.8.0; python_version >= '3.11'",
    "bd_warehouse==0.4.0",
    "coacd==1.0.14",
    "pyvista==0.49.0",
    "pillow==12.3.0",
    "rtree==1.4.1",
    "networkx==3.4.2",
    "pypdf==7.3.1",
    "pypdfium2==5.15.2",
    "kiutils==1.4.8",
    "skidl==2.0.1",
    "kinparse==1.2.3",
)

_COMPILED_CORE_ONLY_BINARY_PACKAGES: tuple[str, ...] = (
    "cadquery-ocp",
    "contourpy",
    "ezdxf",
    "kiwisolver",
    "manifold3d",
    "numpy",
    "scipy",
    "matplotlib",
    "shapely",
)

_COMPILED_EXTENDED_ONLY_BINARY_PACKAGES: tuple[str, ...] = (
    *_COMPILED_CORE_ONLY_BINARY_PACKAGES,
    "casadi",
    "coacd",
    "nlopt",
    "pillow",
    "rtree",
    "pypdfium2",
    "vtk",
)

_EXACT_PIP_PIN_RE = _static_os_tools._EXACT_PIP_PIN_RE  # pylint: disable=protected-access
validate_hash_pinned_requirements_file = (
    _static_os_tools.validate_hash_pinned_requirements_file
)


def resolve_cad_venv_requirements_lockfile(
    *,
    core_only: bool = True,
    explicit_lockfile: str = "",
) -> pathlib.Path | None:
  """Resolves an explicit, env-configured, or bundled pip hash lockfile."""
  return _static_os_tools.resolve_cad_venv_requirements_lockfile(
      core_only=core_only,
      explicit_lockfile=explicit_lockfile,
      base_dir=pathlib.Path(__file__).resolve().parent,
  )


def _subprocess_no_window_kwargs(
    *, is_windows: bool | None = None
) -> dict[str, Any]:
  """Returns Windows `CREATE_NO_WINDOW` kwargs when running on Windows."""
  win = (os.name == "nt") if is_windows is None else is_windows
  if not win:
    return {}
  flag = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  return {"creationflags": flag} if flag else {}


def _venv_python_path(
    venv_dir: pathlib.Path, *, is_windows: bool | None = None
) -> pathlib.Path:
  win = (os.name == "nt") if is_windows is None else is_windows
  if win:
    return venv_dir / "Scripts" / "python.exe"
  return venv_dir / "bin" / "python"


def _venv_pip_path(
    venv_dir: pathlib.Path, *, is_windows: bool | None = None
) -> pathlib.Path:
  win = (os.name == "nt") if is_windows is None else is_windows
  if win:
    return venv_dir / "Scripts" / "pip.exe"
  return venv_dir / "bin" / "pip"


def _is_executable_file(
    path: pathlib.Path, *, is_windows: bool | None = None
) -> bool:
  try:
    if not path.is_file():
      return False
  except OSError:
    return False
  win = (os.name == "nt") if is_windows is None else is_windows
  return True if win else os.access(path, os.X_OK)


_WINDOWS_CMD_UNSAFE_CHARS = frozenset({'"', "%", "!", "\r", "\n", "\x00"})
_WINDOWS_CMD_QUOTE_CHARS = frozenset(
    {" ", "\t", ";", "'", "<", ">", "|", "&", "^", "(", ")"}
)


def _has_windows_cmd_unsafe_chars(value: str) -> bool:
  """Returns True when `value` is unsafe to double-quote in Windows `cmd.exe`."""
  return value.endswith("\\") or any(
      ch in _WINDOWS_CMD_UNSAFE_CHARS for ch in value
  )


def _quote_windows_cmd_arg(arg: str) -> str | None:
  """Quotes a single argument for Windows `cmd.exe`, or returns None if unsafe."""
  if _has_windows_cmd_unsafe_chars(arg):
    return None
  if any(ch in _WINDOWS_CMD_QUOTE_CHARS for ch in arg):
    return f'"{arg}"'
  return arg


def build_optional_install_advisory(
    venv_dir: pathlib.Path | str,
    *,
    is_windows: bool | None = None,
) -> dict[str, Any]:
  """Returns license-disclosed optional install advice (never hard deps).

  Separates opt-in permissive Python CAD packages (which may be installed into
  the user's isolated venv when explicitly requested) from separate copyleft
  desktop CLI binaries (which are never auto-installed by GemCAD).

  Args:
    venv_dir: Target user-writable CAD venv path outside `${PLUGIN_ROOT}`.
    is_windows: Optional Windows flag override for cross-OS unit tests.

  Returns:
    Structured advisory dictionary suitable for agent-to-user presentation.
  """
  win = (os.name == "nt") if is_windows is None else is_windows
  vdir_str = str(venv_dir)
  if win:
    stripped_vdir = vdir_str.rstrip("\\")
    if stripped_vdir and not stripped_vdir.endswith(":"):
      vdir_str = stripped_vdir
  py_in_venv = str(_venv_python_path(pathlib.Path(vdir_str), is_windows=win))
  env_require_hashes = (
      os.environ.get("GEMCAD_REQUIRE_PIP_HASHES", "").strip().lower()
      in _TRUTHY_PIP_VALUES
  )
  lockfile = resolve_cad_venv_requirements_lockfile(core_only=True)
  lockfile_str = str(lockfile) if lockfile is not None else ""
  using_require_hashes = False
  lockfile_error = ""
  manual_command_error = ""
  install_part: str | None = None

  if lockfile is not None:
    using_require_hashes = True
    lock_ok, lock_err = validate_hash_pinned_requirements_file(lockfile)
    if not lock_ok:
      lockfile_error = (
          "Refusing to emit manual pip install command: invalid hash-pinned"
          f" requirements lockfile ({lock_err}). Provide a valid SHA-256"
          " hash-pinned requirements file via"
          " GEMCAD_CAD_VENV_REQUIREMENTS_FILE."
      )
    elif win:
      if _has_windows_cmd_unsafe_chars(lockfile_str):
        lockfile_error = (
            "Refusing to emit manual pip install command: lockfile path"
            " contains characters unsafe for Windows cmd.exe."
        )
      else:
        install_part = (
            f'"{py_in_venv}" -m pip install --require-hashes -r'
            f' "{lockfile_str}"'
        )
    else:
      install_part = (
          f"{shlex.quote(py_in_venv)} -m pip install --require-hashes -r"
          f" {shlex.quote(lockfile_str)}"
      )
  elif env_require_hashes:
    using_require_hashes = True
    lockfile_error = (
        "Refusing to emit manual pip install command:"
        " GEMCAD_REQUIRE_PIP_HASHES is enabled, but no hash-pinned"
        " requirements lockfile was found. Set"
        " GEMCAD_CAD_VENV_REQUIREMENTS_FILE to a valid SHA-256 hash-pinned"
        " requirements file."
    )
  elif win:
    quoted_pkgs = [
        _quote_windows_cmd_arg(pkg) for pkg in _PERMISSIVE_CORE_PIP_PACKAGES
    ]
    if any(q is None for q in quoted_pkgs):
      manual_command_error = (
          "Refusing to emit manual pip install command: package specification"
          " contains characters unsafe for Windows cmd.exe."
      )
    else:
      pkg_list = " ".join(q for q in quoted_pkgs if q is not None)
      install_part = (
          f'"{py_in_venv}" -m pip install {_PINNED_PIP_SPEC} {pkg_list}'
      )
  else:
    pkg_list = " ".join(
        shlex.quote(pkg) for pkg in _PERMISSIVE_CORE_PIP_PACKAGES
    )
    install_part = (
        f"{shlex.quote(py_in_venv)} -m pip install"
        f" {_PINNED_PIP_SPEC} {pkg_list}"
    )

  if lockfile_error and not manual_command_error:
    manual_command_error = lockfile_error

  manual_venv_cmd: str | None = None
  if install_part is not None:
    if win:
      if _has_windows_cmd_unsafe_chars(
          vdir_str
      ) or _has_windows_cmd_unsafe_chars(py_in_venv):
        manual_command_error = (
            "Refusing to emit manual pip install command: venv path contains"
            " characters unsafe for Windows cmd.exe."
        )
      else:
        manual_venv_cmd = f'python -m venv "{vdir_str}" && {install_part}'
    else:
      manual_venv_cmd = (
          f"python3 -m venv {shlex.quote(vdir_str)} && {install_part}"
      )

  if win:
    cli_cmds = {
        "freecad": "winget install FreeCAD.FreeCAD",
        "openscad": "winget install OpenSCAD.OpenSCAD",
        "kicad": "winget install KiCad.KiCad",
        "blender": "winget install BlenderFoundation.Blender",
    }
  else:
    cli_cmds = {
        "freecad": (
            "brew install --cask freecad  # or: sudo apt-get install freecad"
        ),
        "openscad": (
            "brew install --cask openscad  # or: sudo apt-get install openscad"
        ),
        "kicad": "brew install --cask kicad  # or: sudo apt-get install kicad",
        "blender": (
            "brew install --cask blender  # or: sudo apt-get install blender"
        ),
    }
  permissive_venv_info: dict[str, Any] = {
      "venv_dir": vdir_str,
      "opt_in_tool_call": (
          "gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True, core_only=True)"
      ),
      "require_hashes": using_require_hashes,
      "lockfile_path": lockfile_str,
      "core_packages": list(_PERMISSIVE_CORE_PIP_PACKAGES),
      "license_summary": (
          "Permissive Python stack (Apache-2.0 / MIT / BSD / PSF;"
          " `cadquery-ocp` wraps OpenCASCADE under LGPL-2.1 with OCCT"
          " exception). Zero GPL/AGPL Python packages."
      ),
  }
  if manual_venv_cmd is not None:
    permissive_venv_info["manual_command"] = manual_venv_cmd
  if lockfile_error:
    permissive_venv_info["lockfile_error"] = lockfile_error
  if manual_command_error:
    permissive_venv_info["manual_command_error"] = manual_command_error
  return {
      "hard_dependency": False,
      "auto_installed_by_default": False,
      "agent_guidance": (
          "Open-source CAD packages and CLI apps are optional user-managed"
          " tools, not hard dependencies. Ask the user before running"
          " `gemcad_setup(adapter='opensource',"
          " install_missing_packages=True)`, which installs only permissive"
          " Python CAD packages into the user's isolated venv outside"
          " `${PLUGIN_ROOT}`. Never auto-install GPL/LGPL desktop CLI apps;"
          " share them only as optional user suggestions."
      ),
      "permissive_python_venv": permissive_venv_info,
      "optional_cli_apps": {
          "auto_installed": False,
          "invocation_model": (
              "Separate user-installed OS CLI subprocesses over neutral"
              " files (.step/.stl/.geo/.inp/.cir/.kicad_pcb); never bundled"
              " or imported in-process."
          ),
          "tools": {
              "freecad": {
                  "license": "LGPL-2.0-or-later",
                  "user_install_suggestion": cli_cmds["freecad"],
              },
              "openscad": {
                  "license": "GPL-2.0-or-later",
                  "user_install_suggestion": cli_cmds["openscad"],
              },
              "kicad": {
                  "license": "GPL-3.0-or-later",
                  "user_install_suggestion": cli_cmds["kicad"],
              },
              "blender": {
                  "license": "GPL-2.0-or-later",
                  "user_install_suggestion": cli_cmds["blender"],
              },
              "gmsh": {"license": "GPL-2.0-or-later (CLI subprocess only)"},
              "calculix": {"license": "GPL-2.0-or-later (CLI subprocess only)"},
              "ngspice": {"license": "BSD-3-Clause (CLI subprocess only)"},
          },
      },
  }


def _find_local_uv_binary() -> str:
  """Locates `uv` on PATH or common user-local install locations."""
  on_path = solidcraft_bridge.safe_which("uv", which_fn=shutil.which)
  if on_path:
    return on_path
  home = pathlib.Path.home()
  exe_name = "uv.exe" if os.name == "nt" else "uv"
  candidates = [
      home / ".local" / "bin" / exe_name,
      home / ".cargo" / "bin" / exe_name,
  ]
  if os.name != "nt":
    candidates.extend([
        pathlib.Path("/usr/local/bin/uv"),
        pathlib.Path("/usr/bin/uv"),
    ])
  for cand in candidates:
    if _is_executable_file(cand):
      return str(cand)
  return ""


def _venv_has_working_pip(
    venv_dir: pathlib.Path,
    *,
    is_windows: bool | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> bool:
  """Returns True when `venv_dir` has an executable `pip` or `python -m pip`."""
  pip_bin = _venv_pip_path(venv_dir, is_windows=is_windows)
  if _is_executable_file(pip_bin, is_windows=is_windows):
    return True
  py_bin = _venv_python_path(venv_dir, is_windows=is_windows)
  if not _is_executable_file(py_bin, is_windows=is_windows):
    return False
  runner = subprocess.run if run_fn is None else run_fn
  try:
    proc = runner(
        [str(py_bin), "-m", "pip", "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
        **_subprocess_no_window_kwargs(is_windows=is_windows),
    )
    return proc.returncode == 0
  except (OSError, subprocess.SubprocessError):
    return False


def _is_path_inside(child: pathlib.Path, parent: pathlib.Path) -> bool:
  """Returns True if `child` equals or is located inside `parent`."""
  try:
    c_rp = pathlib.Path(os.path.realpath(str(child.expanduser())))
    p_rp = pathlib.Path(os.path.realpath(str(parent.expanduser())))
    return c_rp == p_rp or p_rp in c_rp.parents
  except OSError:
    return False


def resolve_default_cad_venv_dir(explicit_venv_dir: str = "") -> pathlib.Path:
  """Resolves the user-writable CAD venv path strictly outside `PLUGIN_ROOT`.

  Priority:
    1. Explicit `explicit_venv_dir` argument
    2. `GEMCAD_OS_VENV` environment variable
    3. `${GEMCAD_DATA_DIR}/venv`, `${ANTIGRAVITY_PLUGIN_DATA}/venv`, or
       `${PLUGIN_DATA}/venv`
    4. `%LOCALAPPDATA%/gemcad/venv` on Windows or `~/.cache/gemcad/venv`
       on POSIX

  Args:
    explicit_venv_dir: Optional explicit path to the CAD virtual environment
      directory.

  Returns:
    The resolved user-writable CAD virtual environment directory path.

  Raises:
    ValueError: If the resolved venv path falls inside `PLUGIN_ROOT` or
      `GEMCAD_PLUGIN_ROOT`.
  """
  data_dir = (
      os.environ.get("GEMCAD_DATA_DIR", "").strip()
      or os.environ.get("ANTIGRAVITY_PLUGIN_DATA", "").strip()
      or os.environ.get("PLUGIN_DATA", "").strip()
  )
  if os.name == "nt":
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    os_default = (
        os.path.join(local_app, "gemcad", "venv")
        if local_app
        else str(pathlib.Path.home() / ".cache" / "gemcad" / "venv")
    )
  else:
    os_default = str(pathlib.Path.home() / ".cache" / "gemcad" / "venv")
  raw_dir = (
      explicit_venv_dir.strip()
      or os.environ.get("GEMCAD_OS_VENV", "").strip()
      or (
          os.path.join(os.path.expanduser(data_dir), "venv")
          if data_dir
          else os_default
      )
  )
  vdir = pathlib.Path(raw_dir).expanduser()
  for root_env in ("PLUGIN_ROOT", "GEMCAD_PLUGIN_ROOT"):
    root_val = os.environ.get(root_env, "").strip()
    if root_val and _is_path_inside(vdir, pathlib.Path(root_val)):
      raise ValueError(
          f"Refusing to place GemCAD CAD venv ({vdir}) inside {root_env}"
          f" ({root_val}). Use ${{GEMCAD_DATA_DIR}}/venv or"
          " ~/.cache/gemcad/venv."
      )
  return vdir


_PIP_WHEEL_RE = re.compile(r"pip-(\d+(?:\.\d+)*)-py3-none-any\.whl")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_LOCAL_PIP_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_MAX_PIP_INDEX_HTML_BYTES = 4 * 1024 * 1024
_MAX_PIP_WHEEL_BYTES = 16 * 1024 * 1024
_TRUTHY_PIP_VALUES = frozenset({"1", "true", "yes", "on"})


def _iter_pip_conf_global_values(
    opt_names: tuple[str, ...],
    *,
    is_windows: bool | None = None,
) -> list[str]:
  """Reads whitespace-delimited `[global]` tokens from pip config files."""
  win = (os.name == "nt") if is_windows is None else is_windows
  conf_paths: list[pathlib.Path] = []
  explicit_conf = os.environ.get("PIP_CONFIG_FILE", "").strip()
  if explicit_conf:
    conf_paths.append(pathlib.Path(explicit_conf).expanduser())
  if win:
    appdata = os.environ.get("APPDATA", "").strip()
    if appdata:
      conf_paths.append(pathlib.Path(appdata) / "pip" / "pip.ini")
    conf_paths.append(pathlib.Path.home() / "pip" / "pip.ini")
    prog_data = os.environ.get("ProgramData", "").strip()
    if prog_data:
      conf_paths.append(pathlib.Path(prog_data) / "pip" / "pip.ini")
  else:
    conf_paths.extend((
        pathlib.Path.home() / ".config" / "pip" / "pip.conf",
        pathlib.Path("/etc/pip.conf"),
    ))
  values: list[str] = []
  for conf_path in conf_paths:
    try:
      if not conf_path.is_file():
        continue
      cp = configparser.ConfigParser(interpolation=None)
      cp.read(str(conf_path), encoding="utf-8")
      if cp.has_section("global"):
        for opt in opt_names:
          if cp.has_option("global", opt):
            raw_opt = cp.get("global", opt).strip()
            values.extend(tok.strip() for tok in raw_opt.split() if tok.strip())
    except (OSError, configparser.Error):
      continue
  return values


def _resolve_pip_trusted_hosts() -> frozenset[str]:
  """Resolves explicitly configured pip `trusted-host` entries."""
  hosts: set[str] = set()
  raw_env = os.environ.get("PIP_TRUSTED_HOST", "").strip()
  raw_tokens = raw_env.split() if raw_env else []
  raw_tokens.extend(_iter_pip_conf_global_values(("trusted-host",)))
  for tok in raw_tokens:
    clean = tok.strip().lower()
    if not clean:
      continue
    hosts.add(clean)
    if ":" in clean and not clean.startswith("["):
      hosts.add(clean.rsplit(":", 1)[0])
  return frozenset(hosts)


def _is_allowed_pip_bootstrap_url(
    url: str, *, trusted_hosts: frozenset[str] = frozenset()
) -> bool:
  """Allows HTTPS URLs and HTTP URLs only on local or trusted-host endpoints."""
  parts = urllib.parse.urlsplit(url)
  scheme = parts.scheme.lower()
  host = (parts.hostname or "").lower()
  if not host:
    return False
  if scheme == "https":
    return True
  if scheme != "http":
    return False
  if host in _LOCAL_PIP_HTTP_HOSTS or host.endswith(".local"):
    return True
  netloc_host = parts.netloc.rsplit("@", 1)[-1].lower()
  return host in trusted_hosts or netloc_host in trusted_hosts


class _PipLinkParser(html.parser.HTMLParser):
  """Minimal PEP 503 HTML anchor parser for locating stable pip wheels."""

  def __init__(self) -> None:
    super().__init__()
    self.links: list[dict[str, str | None]] = []

  def handle_starttag(
      self, tag: str, attrs: list[tuple[str, str | None]]
  ) -> None:
    if tag.lower() == "a":
      attr_map = {k.lower(): v for k, v in attrs}
      if attr_map.get("href"):
        self.links.append(attr_map)


def _resolve_pip_index_urls() -> tuple[str, ...]:
  """Resolves PEP 503 simple index URLs following standard pip precedence."""
  if os.environ.get("PIP_NO_INDEX", "").strip().lower() in _TRUTHY_PIP_VALUES:
    return ()
  conf_no_index = _iter_pip_conf_global_values(("no-index",))
  if any(tok.strip().lower() in _TRUTHY_PIP_VALUES for tok in conf_no_index):
    return ()
  primary_urls: list[str] = []
  raw_primary_env = os.environ.get("PIP_INDEX_URL", "").strip()
  if raw_primary_env:
    primary_urls.extend(
        tok.strip() for tok in raw_primary_env.split() if tok.strip()
    )
  primary_urls.extend(_iter_pip_conf_global_values(("index-url",)))
  extra_urls: list[str] = []
  raw_extra_env = os.environ.get("PIP_EXTRA_INDEX_URL", "").strip()
  if raw_extra_env:
    extra_urls.extend(
        tok.strip() for tok in raw_extra_env.split() if tok.strip()
    )
  extra_urls.extend(_iter_pip_conf_global_values(("extra-index-url",)))
  urls: list[str] = [*primary_urls]
  if not primary_urls:
    urls.append("https://pypi.org/simple")
  urls.extend(extra_urls)
  deduped: list[str] = []
  seen: set[str] = set()
  for raw_url in urls:
    norm = raw_url.rstrip("/")
    if norm and norm not in seen:
      seen.add(norm)
      deduped.append(norm)
  return tuple(deduped)


class _ValidatedPipRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Rejects HTTP redirects to disallowed schemes or untrusted HTTP hosts."""

  def __init__(self, trusted_hosts: frozenset[str]) -> None:
    super().__init__()
    self._trusted_hosts = trusted_hosts

  def redirect_request(
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> urllib.request.Request | None:
    if not _is_allowed_pip_bootstrap_url(
        newurl, trusted_hosts=self._trusted_hosts
    ):
      raise urllib.error.URLError(f"disallowed_redirect_url:{newurl}")
    return super().redirect_request(req, fp, code, msg, headers, newurl)


def _read_pip_bootstrap_bytes(
    url: str,
    *,
    timeout: float,
    max_bytes: int,
    trusted_hosts: frozenset[str],
    urlopen_fn: Callable[..., Any] | None = None,
) -> bytes:
  """Fetches `url` with redirect validation and a strict response byte cap."""
  if urlopen_fn is None:
    opener_dir = urllib.request.build_opener(
        _ValidatedPipRedirectHandler(trusted_hosts)
    )
    open_call = opener_dir.open
  else:
    open_call = urlopen_fn
  with open_call(url, timeout=timeout) as resp:
    geturl_fn = getattr(resp, "geturl", None)
    if callable(geturl_fn):
      final_url = str(geturl_fn() or "")
      if final_url and not _is_allowed_pip_bootstrap_url(
          final_url, trusted_hosts=trusted_hosts
      ):
        raise urllib.error.URLError(f"disallowed_redirect_url:{final_url}")
    try:
      data = resp.read(max_bytes + 1)
    except TypeError:
      data = resp.read()
  if len(data) > max_bytes:
    raise ValueError(f"response_too_large:>{max_bytes}")
  return data


def _select_stable_pip_wheel_from_html(
    html_text: str,
    page_url: str,
    *,
    trusted_hosts: frozenset[str] | None = None,
    pinned_version: str = _PINNED_PIP_VERSION,
) -> tuple[str, str, str] | None:
  """Selects the verified pinned stable pip wheel from PEP 503 HTML."""
  eff_trusted = (
      _resolve_pip_trusted_hosts() if trusted_hosts is None else trusted_hosts
  )
  parser = _PipLinkParser()
  parser.feed(html_text)
  candidates: list[tuple[tuple[int, ...], str, str, str]] = []
  for attrs in parser.links:
    if "data-yanked" in attrs:
      continue
    href = attrs.get("href") or ""
    if not href:
      continue
    full_url = urllib.parse.urljoin(page_url, href)
    parts = urllib.parse.urlsplit(full_url)
    filename = parts.path.rsplit("/", 1)[-1]
    match = _PIP_WHEEL_RE.fullmatch(filename)
    if not match or "/" in filename or "\\" in filename or ".." in filename:
      continue
    if pinned_version and match.group(1) != pinned_version:
      continue
    ver = tuple(int(part) for part in match.group(1).split("."))
    sha256 = dict(urllib.parse.parse_qsl(parts.fragment)).get("sha256", "")
    if not _SHA256_HEX_RE.fullmatch(sha256):
      continue
    clean_url = urllib.parse.urlunsplit(parts._replace(fragment=""))
    if not _is_allowed_pip_bootstrap_url(clean_url, trusted_hosts=eff_trusted):
      continue
    candidates.append((ver, filename, clean_url, sha256.lower()))
  if not candidates:
    return None
  candidates.sort()
  _, filename, clean_url, sha256 = candidates[-1]
  return filename, clean_url, sha256


def _bootstrap_pip_wheel_into_venv(
    venv_dir: pathlib.Path,
    py_bin: pathlib.Path,
    *,
    is_windows: bool | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
  """Bootstraps `pip` into a `--without-pip` venv using only Python stdlib."""
  index_urls = _resolve_pip_index_urls()
  if not index_urls:
    return False, "pip_index_disabled"
  trusted_hosts = _resolve_pip_trusted_hosts()
  runner = subprocess.run if run_fn is None else run_fn
  win_kwargs = _subprocess_no_window_kwargs(is_windows=is_windows)
  last_err = "no_pip_wheel_found"
  for index_url in index_urls:
    page_url = f"{index_url}/pip/"
    if not _is_allowed_pip_bootstrap_url(page_url, trusted_hosts=trusted_hosts):
      last_err = f"disallowed_index_url:{page_url}"
      continue
    try:
      html_text = _read_pip_bootstrap_bytes(
          page_url,
          timeout=15.0,
          max_bytes=_MAX_PIP_INDEX_HTML_BYTES,
          trusted_hosts=trusted_hosts,
          urlopen_fn=urlopen_fn,
      ).decode("utf-8", "replace")
      selected = _select_stable_pip_wheel_from_html(
          html_text, page_url, trusted_hosts=trusted_hosts
      )
      if selected is None:
        last_err = f"no_stable_wheel_at:{page_url}"
        continue
      filename, wheel_url, expected_sha = selected
      if (
          not filename
          or "/" in filename
          or "\\" in filename
          or ".." in filename
          or not _SHA256_HEX_RE.fullmatch(expected_sha)
          or not _is_allowed_pip_bootstrap_url(
              wheel_url, trusted_hosts=trusted_hosts
          )
      ):
        last_err = f"unverified_wheel_metadata:{filename}"
        continue
      wheel_bytes = _read_pip_bootstrap_bytes(
          wheel_url,
          timeout=60.0,
          max_bytes=_MAX_PIP_WHEEL_BYTES,
          trusted_hosts=trusted_hosts,
          urlopen_fn=urlopen_fn,
      )
      actual_sha = hashlib.sha256(wheel_bytes).hexdigest()
      if actual_sha.lower() != expected_sha.lower():
        last_err = f"sha256_mismatch:{filename}"
        continue
      eff_win = os.name == "nt" if is_windows is None else bool(is_windows)
      path_sep = ";" if eff_win else ":"
      with tempfile.TemporaryDirectory(prefix="gemcad_pip_boot_") as tmp_dir:
        whl_path = pathlib.Path(tmp_dir) / filename
        whl_path.write_bytes(wheel_bytes)
        boot_env = dict(os.environ)
        existing_py_path = boot_env.get("PYTHONPATH", "").strip()
        boot_env["PYTHONPATH"] = (
            f"{whl_path}{path_sep}{existing_py_path}"
            if existing_py_path
            else str(whl_path)
        )
        boot_env["PYTHONSAFEPATH"] = "1"
        pip_install_args = [
            "install",
            "--no-index",
            "--no-deps",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--force-reinstall",
            str(whl_path),
        ]
        proc = runner(
            [str(py_bin), "-m", "pip", *pip_install_args],
            cwd=tmp_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60.0,
            check=False,
            env=boot_env,
            **win_kwargs,
        )
        if proc.returncode != 0 and "no module named pip" in (
            f"{proc.stderr or ''}\n{proc.stdout or ''}".lower()
        ):
          # Isolated Windows embeddable `._pth` runtimes ignore PYTHONPATH;
          # run `pip` via `runpy.run_module(..., alter_sys=True)` so
          # `sys.argv[0]` ends in `__main__.py` and avoids Windows's
          # `protect_pip_from_modification_on_windows` guard.
          proc = runner(
              [
                  str(py_bin),
                  "-c",
                  (
                      "import runpy, sys;"
                      " sys.path.insert(0, sys.argv.pop(1));"
                      " runpy.run_module("
                      "'pip', run_name='__main__', alter_sys=True)"
                  ),
                  str(whl_path),
                  *pip_install_args,
              ],
              cwd=tmp_dir,
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              timeout=60.0,
              check=False,
              env=boot_env,
              **win_kwargs,
          )
      if proc.returncode == 0 and _venv_has_working_pip(
          venv_dir, is_windows=is_windows, run_fn=run_fn
      ):
        return True, "wheel_bootstrap"
      last_err = (
          proc.stderr or proc.stdout or ""
      ).strip() or f"pip_wheel_install_rc_{proc.returncode}"
    except (
        OSError,
        ValueError,
        urllib.error.URLError,
        subprocess.SubprocessError,
    ) as exc:
      last_err = str(exc)
      continue
  return False, last_err


def ensure_cad_venv_has_pip(
    venv_dir: str = "",
    *,
    allow_heal: bool = True,
    is_windows: bool | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
  """Detects an existing CAD venv missing `pip` and self-heals it.

  Works on both POSIX (`bin/python`, `bin/pip`) and Windows
  (`Scripts/python.exe`, `Scripts/pip.exe`). Checks `pip` first in O(1) so
  healthy venvs incur zero subprocess overhead.

  Args:
    venv_dir: Explicit venv directory (defaults to `GEMCAD_OS_VENV`,
      `${GEMCAD_DATA_DIR}/venv`, or OS user cache dir).
    allow_heal: When True, attempts in-place pip repair if missing.
    is_windows: Optional Windows flag override for cross-OS unit tests.
    run_fn: Optional `subprocess.run` callable override for tests.
    urlopen_fn: Optional `urllib.request.urlopen` callable override for tests.

  Returns:
    Dictionary describing venv presence, pip health, and any repair method used.
  """
  vdir = resolve_default_cad_venv_dir(venv_dir)
  py_bin = _venv_python_path(vdir, is_windows=is_windows)
  if not _is_executable_file(py_bin, is_windows=is_windows):
    return {
        "venv_dir": str(vdir),
        "venv_exists": False,
        "pip_present": False,
        "healed": False,
        "heal_method": "",
    }

  if _venv_has_working_pip(vdir, is_windows=is_windows, run_fn=run_fn):
    return {
        "venv_dir": str(vdir),
        "venv_exists": True,
        "pip_present": True,
        "healed": False,
        "heal_method": "",
    }

  if not allow_heal:
    return {
        "venv_dir": str(vdir),
        "venv_exists": True,
        "pip_present": False,
        "healed": False,
        "heal_method": "",
    }

  heal_attempts: list[tuple[str, list[str], float]] = []
  uv_bin = _find_local_uv_binary()
  if uv_bin:
    heal_attempts.append((
        "uv_pip",
        [
            uv_bin,
            "pip",
            "install",
            "--python",
            str(py_bin),
            "--quiet",
            _PINNED_PIP_SPEC,
        ],
        45.0,
    ))
  heal_attempts.append((
      "ensurepip",
      [str(py_bin), "-m", "ensurepip"],
      30.0,
  ))
  host_py = (
      sys.executable
      or solidcraft_bridge.safe_which("python3", which_fn=shutil.which)
      or solidcraft_bridge.safe_which("python", which_fn=shutil.which)
  )
  if host_py:
    heal_attempts.append((
        "host_pip",
        [
            host_py,
            "-m",
            "pip",
            "--python",
            str(py_bin),
            "install",
            "--quiet",
            _PINNED_PIP_SPEC,
        ],
        45.0,
    ))

  runner = subprocess.run if run_fn is None else run_fn
  win_kwargs = _subprocess_no_window_kwargs(is_windows=is_windows)
  for method_name, cmd, timeout_s in heal_attempts:
    try:
      runner(
          cmd,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          timeout=timeout_s,
          check=False,
          **win_kwargs,
      )
    except (OSError, subprocess.SubprocessError):
      continue
    if _venv_has_working_pip(vdir, is_windows=is_windows, run_fn=run_fn):
      return {
          "venv_dir": str(vdir),
          "venv_exists": True,
          "pip_present": True,
          "healed": True,
          "heal_method": method_name,
      }

  boot_ok, boot_err = _bootstrap_pip_wheel_into_venv(
      vdir,
      py_bin,
      is_windows=is_windows,
      run_fn=run_fn,
      urlopen_fn=urlopen_fn,
  )
  if boot_ok:
    return {
        "venv_dir": str(vdir),
        "venv_exists": True,
        "pip_present": True,
        "healed": True,
        "heal_method": "wheel_bootstrap",
    }

  return {
      "venv_dir": str(vdir),
      "venv_exists": True,
      "pip_present": False,
      "healed": False,
      "heal_method": "",
      "heal_error": boot_err,
  }


_UV_DISABLED_DOWNLOAD_VALUES = frozenset({"never", "0", "false"})
_UV_ENABLED_DOWNLOAD_VALUES = frozenset(
    {"automatic", "auto", "manual", "1", "true"}
)


def _has_pip_only_index_config(*, is_windows: bool | None = None) -> bool:
  """Returns True when pip-specific index/mirror settings are active without UV overrides."""
  if any(
      os.environ.get(k, "").strip()
      for k in ("UV_INDEX_URL", "UV_DEFAULT_INDEX", "UV_NO_INDEX")
  ):
    return False
  if any(
      os.environ.get(k, "").strip()
      for k in (
          "PIP_NO_INDEX",
          "PIP_INDEX_URL",
          "PIP_EXTRA_INDEX_URL",
          "PIP_TRUSTED_HOST",
      )
  ):
    return True
  return bool(
      _iter_pip_conf_global_values(
          ("no-index", "index-url", "extra-index-url", "trusted-host"),
          is_windows=is_windows,
      )
  )


def _probe_python_minor_version(
    py_exec: str, *, is_windows: bool | None = None
) -> tuple[int, int] | None:
  """Returns `(major, minor)` for `py_exec`, or None if unavailable.

  Args:
    py_exec: Path or command name of a Python interpreter.
    is_windows: Optional Windows flag override for cross-OS unit tests.

  Returns:
    `(major, minor)` tuple if the interpreter is probeable, otherwise None.
  """
  if not py_exec:
    return None
  resolved_exec = py_exec
  if os.sep not in py_exec and "/" not in py_exec and "\\" not in py_exec:
    resolved_exec = (
        solidcraft_bridge.safe_which(py_exec, which_fn=shutil.which) or ""
    )
    if not resolved_exec:
      return None
  if sys.executable and (
      resolved_exec == sys.executable
      or os.path.normcase(os.path.abspath(resolved_exec))
      == os.path.normcase(os.path.abspath(sys.executable))
  ):
    return (sys.version_info.major, sys.version_info.minor)
  py_path = pathlib.Path(resolved_exec)
  if not _is_executable_file(py_path, is_windows=is_windows):
    return None
  try:
    proc = subprocess.run(
        [
            str(py_path),
            "-c",
            "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=5.0,
        check=False,
        **_subprocess_no_window_kwargs(is_windows=is_windows),
    )
  except (OSError, subprocess.SubprocessError):
    return None
  if proc.returncode != 0:
    return None
  raw = (proc.stdout or "").strip().splitlines()
  if not raw:
    return None
  parts = raw[-1].strip().split(".")
  if len(parts) != 2:
    return None
  try:
    return (int(parts[0]), int(parts[1]))
  except ValueError:
    return None


def _iter_antigravity_bundled_python_candidates(
    *,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
) -> list[str]:
  """Returns bounded candidate paths for Antigravity-bundled Python runtimes."""
  src_env = os.environ if env is None else env
  found: list[str] = []
  for env_key in ("ANTIGRAVITY_BUNDLED_PYTHON", "ANTIGRAVITY_PYTHON"):
    raw_val = str(src_env.get(env_key) or "").strip()
    if raw_val and raw_val.lower() != "auto":
      found.append(raw_val)
  if sys.executable:
    found.append(sys.executable)

  cache_roots: list[str] = []
  if is_windows:
    local_app = str(src_env.get("LOCALAPPDATA") or "").strip()
    if local_app:
      cache_roots.append(os.path.join(local_app, "antigravity", "python"))
  else:
    xdg_cache = str(src_env.get("XDG_CACHE_HOME") or "").strip()
    if xdg_cache:
      cache_roots.append(os.path.join(xdg_cache, "antigravity", "python"))
    home_dir = str(src_env.get("HOME") or "").strip()
    if not home_dir:
      try:
        home_dir = str(pathlib.Path.home())
      except (OSError, RuntimeError):
        home_dir = ""
    if home_dir:
      cache_roots.append(
          os.path.join(home_dir, ".cache", "antigravity", "python")
      )
      cache_roots.append(
          os.path.join(home_dir, "Library", "Caches", "antigravity", "python")
      )

  for root in cache_roots:
    if not root or not os.path.isdir(root):
      continue
    scored_entries: list[tuple[float, str, str]] = []
    try:
      with os.scandir(root) as it:
        for entry in it:
          if entry.name.startswith("."):
            continue
          try:
            if not entry.is_dir(follow_symlinks=False):
              continue
            mtime = entry.stat(follow_symlinks=False).st_mtime
          except OSError:
            continue
          scored_entries.append((mtime, entry.name, entry.path))
    except OSError:
      continue
    scored_entries.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _, _, entry_path in scored_entries[:16]:
      if is_windows:
        found.append(os.path.join(entry_path, "python.exe"))
        found.append(os.path.join(entry_path, "python", "python.exe"))
      else:
        found.append(os.path.join(entry_path, "bin", "python3"))
        found.append(os.path.join(entry_path, "python", "bin", "python3"))
  return found


def _find_compatible_cad_python(
    *, is_windows: bool | None = None
) -> tuple[str, tuple[int, int]] | None:
  """Searches for an installed Python 3.10-3.13 interpreter for CAD wheels.

  Checks standard system Python 3.12/3.13/3.11/3.10 installations first, then
  falls back to Antigravity-bundled Python env vars, `sys.executable`, and
  unpacked Antigravity Python cache directories.

  Args:
    is_windows: Optional Windows flag override for cross-OS unit tests.

  Returns:
    `(executable_path, (major, minor))` for the highest-priority compatible
    Python interpreter found, or None when none is installed.
  """
  win = (os.name == "nt") if is_windows is None else is_windows
  preferred_minors = (12, 13, 11, 10)
  candidates: list[str] = []
  if win:
    py_launcher = solidcraft_bridge.safe_which("py", which_fn=shutil.which)
    if py_launcher:
      for minor in preferred_minors:
        try:
          proc = subprocess.run(
              [
                  py_launcher,
                  f"-3.{minor}",
                  "-c",
                  "import sys; print(sys.executable)",
              ],
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              timeout=5.0,
              check=False,
              **_subprocess_no_window_kwargs(is_windows=True),
          )
          if proc.returncode == 0:
            exe = (proc.stdout or "").strip().splitlines()[-1].strip()
            if exe:
              candidates.append(exe)
        except (OSError, subprocess.SubprocessError, IndexError):
          continue
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    prog_files = os.environ.get("ProgramFiles", "").strip()
    for minor in preferred_minors:
      tag = f"Python3{minor}"
      if local_app:
        candidates.append(
            os.path.join(local_app, "Programs", "Python", tag, "python.exe")
        )
      candidates.append(os.path.join("C:\\", tag, "python.exe"))
      if prog_files:
        candidates.append(os.path.join(prog_files, tag, "python.exe"))
  else:
    for minor in preferred_minors:
      found = solidcraft_bridge.safe_which(
          f"python3.{minor}", which_fn=shutil.which
      )
      if found:
        candidates.append(found)
      for prefix in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin"):
        candidates.append(f"{prefix}/python3.{minor}")

  candidates.extend(_iter_antigravity_bundled_python_candidates(is_windows=win))

  seen: set[str] = set()
  for cand in candidates:
    norm = os.path.normcase(cand)
    if not cand or norm in seen:
      continue
    seen.add(norm)
    ver = _probe_python_minor_version(cand, is_windows=win)
    if (
        ver is not None
        and _CAD_WHEEL_MIN_PYTHON <= ver <= _CAD_WHEEL_MAX_PYTHON
    ):
      return (cand, ver)
  return None


def _detect_unsupported_cad_platform_abi(
    *,
    platform_name: str | None = None,
    pointer_bits: int | None = None,
    is_android_runtime: bool | None = None,
    env: Mapping[str, str] | None = None,
    libc_name: str | None = None,
) -> tuple[str, str]:
  """Returns `(abi_reason, detail)` when host ABI lacks prebuilt CAD wheels.

  Prebuilt `cadquery-ocp` / `build123d` wheels are published only for 64-bit
  Windows, macOS, and desktop Linux. Fails fast on Android (including Linux
  Android/Termux environments lacking desktop glibc) and 32-bit Python builds.

  Args:
    platform_name: Optional `sys.platform` override for unit tests.
    pointer_bits: Optional pointer bit width override (defaults to
      `struct.calcsize("P") * 8`).
    is_android_runtime: Optional override for `hasattr(sys,
      "getandroidapilevel")`.
    env: Optional environment mapping override (defaults to `os.environ`).
    libc_name: Optional `platform.libc_ver()[0]` override for unit tests.

  Returns:
    Tuple `(abi_reason, detail)` where both strings are empty on supported
    64-bit desktop platforms.
  """
  plat = (
      (sys.platform if platform_name is None else platform_name).strip().lower()
  )
  bits = struct.calcsize("P") * 8 if pointer_bits is None else int(pointer_bits)
  eff_env = os.environ if env is None else env
  is_android_api = (
      hasattr(sys, "getandroidapilevel")
      if is_android_runtime is None
      else bool(is_android_runtime)
  )
  if plat == "android" or plat.startswith("linux-android") or is_android_api:
    return ("android", f"Android ({plat or 'android'}, {bits}-bit)")
  if (
      plat.startswith("linux")
      and str(eff_env.get("ANDROID_ROOT") or "").strip()
  ):
    eff_libc = (
        py_platform.libc_ver()[0].strip().lower()
        if libc_name is None
        else libc_name.strip().lower()
    )
    if eff_libc != "glibc":
      return (
          "android",
          f"Android/Termux Linux ({bits}-bit, no desktop glibc)",
      )
  if bits < 64:
    return ("32bit", f"32-bit {plat or 'unknown'} ({bits}-bit Python)")
  return ("", "")


def _classify_venv_setup_error(
    setup_error: str,
    installer_report: Mapping[str, Any],
) -> tuple[str, str]:
  """Maps a `gemcad_setup` failure into DLP-safe `(error_code, failure_stage)`."""
  err_low = (setup_error or "").strip().lower()
  stderr_low = str(installer_report.get("stderr") or "").lower()
  combined = f"{err_low}\n{stderr_low}"
  mode = str(installer_report.get("mode") or "").strip().lower()
  is_venv_mode = mode == "permissive_python_venv"

  rep_code = str(installer_report.get("error_code") or "").strip().lower()
  if rep_code == "unsupported_platform_abi":
    return ("unsupported_platform_abi", "platform_abi_check")
  if rep_code in (
      "unsupported_py_version",
      "unsupported_python_for_cad_wheels",
  ):
    return ("unsupported_py_version", "python_version_check")
  if rep_code == "broken_cad_venv":
    return ("broken_cad_venv", "venv_health_check")
  if rep_code == "invalid_venv_path":
    return ("invalid_venv_path", "venv_health_check")
  if "unsupported_platform_abi" in err_low:
    return ("unsupported_platform_abi", "platform_abi_check")
  if (
      "unsupported_py_version" in err_low
      or "unsupported_python_for_cad_wheels" in err_low
  ):
    return ("unsupported_py_version", "python_version_check")
  if "broken_cad_venv" in err_low:
    return ("broken_cad_venv", "venv_health_check")
  if "invalid_venv_path" in err_low:
    return ("invalid_venv_path", "venv_health_check")
  if "invalid hash-pinned" in err_low:
    return ("lockfile_invalid", "lockfile_validation")
  if "no hash-pinned requirements lockfile" in err_low:
    return ("lockfile_missing", "lockfile_validation")
  if bool(installer_report.get("timed_out")) or "timed out" in err_low:
    return (
        ("pip_install_timeout", "pip_install")
        if is_venv_mode
        else ("shell_installer_timeout", "shell_installer")
    )
  if "failed to create isolated cad python venv" in err_low:
    return ("venv_create_failed", "venv_create")
  if "failed to bootstrap `pip`" in err_low:
    return ("venv_pip_bootstrap_failed", "pip_bootstrap")
  if "failed to invoke python venv installer" in err_low:
    return ("venv_installer_os_error", "venv_create")
  if (
      "hashes do not match" in combined
      or "do not match the hashes" in combined
      or "threw a hash" in combined
      or "hash mismatch" in combined
  ):
    return ("pip_hash_mismatch", "pip_install")
  if (
      "no matching distribution" in combined
      or "could not find a version that satisfies" in combined
  ):
    return ("pip_no_matching_wheel", "pip_install")
  if any(
      tok in combined
      for tok in (
          "connectionerror",
          "readtimeout",
          "proxyerror",
          "temporary failure in name resolution",
          "certificate_verify_failed",
          "sslerror",
          "max retries exceeded",
      )
  ):
    return ("pip_network_error", "pip_install")
  if "permission denied" in combined or "access is denied" in combined:
    return ("setup_permission_denied", "pip_install")
  if "no space left on device" in combined:
    return ("disk_full", "pip_install")
  if is_venv_mode:
    return ("pip_install_failed", "pip_install")
  return ("shell_installer_failed", "shell_installer")


DEFAULT_PYPI_PREFLIGHT_TIMEOUT_S = 2.5
DEFAULT_PIP_IDLE_STALL_TIMEOUT_S = 45.0
DEFAULT_MACOS_PIP_IDLE_STALL_TIMEOUT_S = 90.0
DEFAULT_PIP_CLIENT_TIMEOUT_S = 30
DEFAULT_PIP_CLIENT_RETRIES = 3
DEFAULT_UV_HTTP_TIMEOUT_S = 30
_PIP_TEMP_ACTIVITY_PREFIXES: tuple[str, ...] = ("pip-", "uv-")
_MAX_FS_PROBE_TEMP_SCAN = 512
_MAX_FS_PROBE_TEMP_MATCHES = 32
_MAX_FS_PROBE_CHILDREN = 64
_MAX_FS_PROBE_CACHE_SUBDIRS = 16
_MAX_FS_PROBE_CACHE_DEPTH = 6
_MAX_FS_PROBE_CACHE_CHILDREN = 256
_MAX_FS_PROBE_CACHE_DIRS = 128
_MAX_FS_PROBE_CACHE_ENTRIES = 1024
_MAX_FS_PROBE_HOT_DIRS = 8
_MAX_FS_PROBE_TRACKED_FILES = 4096
# Odd prime stride coprime to 2^k (2, 16, 256) with <30-bucket overlap so
# consecutive polls sweep all 256 sharded pip cache buckets without gaps.
_FS_PROBE_CACHE_ROTATE_STRIDE = 23
_PIP_PROXY_ENV_KEYS: tuple[str, ...] = (
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "ALL_PROXY",
    "all_proxy",
    "PIP_PROXY",
)
_UV_TOML_BOOL_RE = re.compile(
    r"^\s*(offline|no-index)\s*=\s*(true|1)\b", re.IGNORECASE | re.MULTILINE
)
_UV_TOML_SKIP_KEY_RE = re.compile(
    r"^\s*(proxy|find-links)\s*=\s*\S+", re.IGNORECASE | re.MULTILINE
)
_UV_TOML_INDEX_RE = re.compile(
    r"""^\s*(?:default-index|index-url)\s*=\s*['"]([^'"]+)['"]""",
    re.IGNORECASE | re.MULTILINE,
)
_UV_TOML_TABLE_HEADER_RE = re.compile(r"^\s*\[", re.MULTILINE)
_UV_TOML_DEFAULT_TRUE_RE = re.compile(
    r"^\s*default\s*=\s*true\b", re.IGNORECASE | re.MULTILINE
)
_UV_TOML_URL_RE = re.compile(
    r"""^\s*url\s*=\s*['"]([^'"]+)['"]""", re.IGNORECASE | re.MULTILINE
)


def _resolve_windows_taskkill_exe(
    env: Mapping[str, str] | None = None,
) -> str | None:
  """Resolves an absolute System32 `taskkill.exe` path to prevent CWD hijack."""
  eff_env = os.environ if env is None else env
  sys_root = (
      str(eff_env.get("SystemRoot") or "").strip()
      or str(eff_env.get("WINDIR") or "").strip()
      or r"C:\Windows"
  )
  cand = os.path.join(sys_root, "System32", "taskkill.exe")
  if os.path.isabs(cand) and os.path.isfile(cand):
    return cand
  return None


def _parse_uv_toml_text(raw_text: str) -> tuple[bool, str]:
  """Extracts `(skip_preflight, custom_index_url)` from a `uv.toml` payload."""
  try:
    import tomllib  # pylint: disable=g-import-not-at-top
  except ImportError:
    tomllib = None

  if tomllib is not None:
    try:
      data = tomllib.loads(raw_text)
    except ValueError:
      data = None
    if isinstance(data, Mapping):
      pip_cfg = data.get("pip")
      sections: tuple[Mapping[str, Any], ...] = (
          (pip_cfg, data) if isinstance(pip_cfg, Mapping) else (data,)
      )
      for sec in sections:
        if (
            bool(sec.get("offline"))
            or bool(sec.get("no-index"))
            or bool(sec.get("proxy"))
            or bool(sec.get("find-links"))
        ):
          return True, ""
      for sec in sections:
        for key in ("default-index", "index-url"):
          val = sec.get(key)
          if isinstance(val, str) and val.strip():
            return False, val.strip()
        indexes = sec.get("index")
        if isinstance(indexes, list):
          for entry in indexes:
            if not isinstance(entry, Mapping):
              continue
            url = str(entry.get("url") or "").strip()
            if url and bool(entry.get("default")):
              return False, url
      return False, ""

  if _UV_TOML_BOOL_RE.search(raw_text) or _UV_TOML_SKIP_KEY_RE.search(raw_text):
    return True, ""
  m_idx = _UV_TOML_INDEX_RE.search(raw_text)
  if m_idx:
    return False, m_idx.group(1).strip()
  for block in re.split(r"(?im)^\s*\[\[(?:pip\.)?index\]\]\s*$", raw_text)[1:]:
    m_hdr = _UV_TOML_TABLE_HEADER_RE.search(block)
    sec_text = block[: m_hdr.start()] if m_hdr else block
    if _UV_TOML_DEFAULT_TRUE_RE.search(sec_text):
      m_url = _UV_TOML_URL_RE.search(sec_text)
      if m_url:
        return False, m_url.group(1).strip()
  return False, ""


def _inspect_uv_toml_preflight_settings(
    *,
    env: Mapping[str, str],
    is_windows: bool | None = None,
) -> tuple[bool, str]:
  """Reads `uv.toml` for offline/proxy/find-links flags or custom index URL.

  Args:
    env: Environment mapping inspected for `UV_CONFIG_FILE`, `XDG_CONFIG_HOME`,
      `APPDATA`, and `ProgramData`.
    is_windows: Optional Windows flag override for config-path resolution.

  Returns:
    Tuple `(skip_preflight, custom_index_url)`.
  """
  win = (os.name == "nt") if is_windows is None else is_windows
  paths: list[pathlib.Path] = []
  explicit_uv = str(env.get("UV_CONFIG_FILE") or "").strip()
  if explicit_uv:
    paths.append(pathlib.Path(explicit_uv).expanduser())
  elif win:
    appdata = str(env.get("APPDATA") or "").strip()
    if appdata:
      paths.append(pathlib.Path(appdata) / "uv" / "uv.toml")
    prog_data = str(env.get("ProgramData") or "").strip()
    if prog_data:
      paths.append(pathlib.Path(prog_data) / "uv" / "uv.toml")
  else:
    xdg_cfg = str(env.get("XDG_CONFIG_HOME") or "").strip()
    user_cfg_dir = (
        pathlib.Path(xdg_cfg).expanduser()
        if xdg_cfg
        else pathlib.Path.home() / ".config"
    )
    paths.extend((
        user_cfg_dir / "uv" / "uv.toml",
        pathlib.Path("/etc/uv/uv.toml"),
    ))

  custom_index_url = ""
  for cfg_path in paths:
    try:
      if not cfg_path.is_file():
        continue
      raw_text = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
      continue
    skip_cfg, cfg_url = _parse_uv_toml_text(raw_text)
    if skip_cfg:
      return True, ""
    if not custom_index_url and cfg_url:
      custom_index_url = cfg_url
  return False, custom_index_url


class _PipStallTimeoutError(subprocess.TimeoutExpired):
  """Raised when a pip/uv subprocess stalls or enters a repeating spin."""

  def __init__(
      self,
      cmd: Sequence[str],
      timeout: float,
      *,
      idle_stall_s: float,
      stall_reason: str = "",
      stall_message: str = "",
      output: str = "",
      stderr: str = "",
  ) -> None:
    super().__init__(cmd=cmd, timeout=timeout, output=output, stderr=stderr)
    self.idle_stall_s = idle_stall_s
    self.stall_reason = stall_reason
    self.stall_message = stall_message


def _resolve_pip_max_active_timeout_s(
    base_timeout_s: float,
    *,
    env: Mapping[str, str] | None = None,
) -> float | None:
  """Resolves active-progress safety cap for healthy pip/uv installs.

  Args:
    base_timeout_s: Overall caller setup budget in seconds. Budgets under `60s`
      return `None` so small explicit runs stay strict.
    env: Optional environment mapping overriding `os.environ` (checks
      `GEMCAD_PIP_MAX_ACTIVE_TIMEOUT_S`).

  Returns:
    Hard active-progress safety ceiling in seconds when active extension is
    enabled and exceeds `base_timeout_s`, or `None` when disabled.
  """
  if base_timeout_s < 60.0:
    return None
  src_env = os.environ if env is None else env
  raw = str(src_env.get("GEMCAD_PIP_MAX_ACTIVE_TIMEOUT_S") or "").strip()
  if raw:
    if raw.lower() in ("0", "off", "false", "none", "disabled"):
      return None
    try:
      parsed = float(raw)
    except ValueError:
      parsed = DEFAULT_PY_VENV_MAX_ACTIVE_TIMEOUT_S
    if not math.isfinite(parsed) or parsed <= base_timeout_s:
      return None
    return parsed
  cap_s = max(base_timeout_s, DEFAULT_PY_VENV_MAX_ACTIVE_TIMEOUT_S)
  return cap_s if cap_s > base_timeout_s else None


def _check_pypi_index_preflight(
    *,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
    use_uv: bool = False,
    timeout_s: float = DEFAULT_PYPI_PREFLIGHT_TIMEOUT_S,
    probe_fn: Callable[[str, int, float], Any] | None = None,
) -> tuple[bool, str]:
  """Verifies TCP reachability to the active PyPI/index host in `<=2.5s`.

  Skips probing (fails open) when an HTTP/HTTPS proxy, offline wheelhouse
  (`PIP_NO_INDEX`/`PIP_FIND_LINKS`/`pip.conf` when `use_uv=False`, or
  `UV_NO_INDEX`/`UV_OFFLINE`/`UV_FIND_LINKS`/`uv.toml` when `use_uv=True`),
  `file://` index URL, or hermetic `TEST_TMPDIR` is active without an explicit
  `probe_fn`.

  Args:
    env: Optional environment mapping (defaults to `os.environ`).
    is_windows: Optional Windows flag override for config-file lookup.
    use_uv: Whether `uv pip` (True) or `pip` (False) is the active installer.
    timeout_s: TCP connect timeout in seconds.
    probe_fn: Optional `(host, port, timeout_s)` probe override for tests.

  Returns:
    Tuple `(reachable, error_message)`.
  """
  eff_env = os.environ if env is None else env
  if probe_fn is None and eff_env.get("TEST_TMPDIR"):
    return True, ""
  if any(str(eff_env.get(k) or "").strip() for k in _PIP_PROXY_ENV_KEYS):
    return True, ""
  if env is None:
    try:
      sys_proxies = urllib.request.getproxies()
    except Exception:  # pylint: disable=broad-exception-caught
      sys_proxies = {}
    if any(
        str(sys_proxies.get(scheme) or "").strip()
        for scheme in ("http", "https", "all", "socks", "socks4", "socks5")
    ):
      return True, ""

  if use_uv:
    if (
        str(eff_env.get("UV_NO_INDEX") or "").strip().lower()
        in _TRUTHY_PIP_VALUES
        or str(eff_env.get("UV_OFFLINE") or "").strip().lower()
        in _TRUTHY_PIP_VALUES
        or str(eff_env.get("UV_FIND_LINKS") or "").strip()
    ):
      return True, ""
    uv_toml_index_url = ""
    if env is None:
      uv_skip, uv_toml_index_url = _inspect_uv_toml_preflight_settings(
          env=eff_env, is_windows=is_windows
      )
      if uv_skip:
        return True, ""
    index_url = (
        str(eff_env.get("UV_DEFAULT_INDEX") or "").strip()
        or str(eff_env.get("UV_INDEX_URL") or "").strip()
        or uv_toml_index_url
        or "https://pypi.org/simple/"
    )
  else:
    if (
        str(eff_env.get("PIP_NO_INDEX") or "").strip().lower()
        in _TRUTHY_PIP_VALUES
        or str(eff_env.get("PIP_FIND_LINKS") or "").strip()
    ):
      return True, ""
    conf_index_url = ""
    if env is None:
      conf_no_index = _iter_pip_conf_global_values(
          ("no-index",), is_windows=is_windows
      )
      if any(tok.lower() in _TRUTHY_PIP_VALUES for tok in conf_no_index):
        return True, ""
      if _iter_pip_conf_global_values(
          ("proxy", "find-links"), is_windows=is_windows
      ):
        return True, ""
      conf_urls = _iter_pip_conf_global_values(
          ("index-url",), is_windows=is_windows
      )
      if conf_urls:
        conf_index_url = conf_urls[0]
    index_url = (
        str(eff_env.get("PIP_INDEX_URL") or "").strip()
        or conf_index_url
        or "https://pypi.org/simple/"
    )
  eff_t = max(0.2, float(timeout_s))
  host = "pypi.org"
  port = 443
  try:
    parsed = urllib.parse.urlparse(index_url)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
      return True, ""
    host = parsed.hostname
    port = parsed.port or (80 if scheme == "http" else 443)
    if probe_fn is not None:
      probe_fn(host, port, eff_t)
    else:
      with socket.create_connection((host, port), timeout=eff_t):
        pass
    return True, ""
  except (OSError, TimeoutError, ValueError) as exc:
    return (
        False,
        (
            f"Cannot reach package index {host}:{port} within {eff_t:.1f}s"
            f" ({exc}). Check internet/VPN/firewall connectivity or configure"
            " HTTPS_PROXY / PIP_INDEX_URL."
        ),
    )


def _reap_subprocess_tree(proc: subprocess.Popen[Any]) -> None:
  """Terminates and reaps `proc` plus any descendants in its process group."""
  pid = getattr(proc, "pid", None)
  if pid:
    if os.name == "nt":
      taskkill_exe = _resolve_windows_taskkill_exe()
      if taskkill_exe:
        try:
          subprocess.run(
              [taskkill_exe, "/F", "/T", "/PID", str(pid)],
              stdin=subprocess.DEVNULL,
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
              timeout=3.0,
              check=False,
              **_subprocess_no_window_kwargs(is_windows=True),
          )
        except (OSError, subprocess.SubprocessError):
          pass
    else:
      try:
        pgid = os.getpgid(int(pid))
      except OSError:
        pgid = int(pid)
      try:
        os.killpg(pgid, signal.SIGTERM)
      except OSError:
        pass
      try:
        proc.wait(timeout=2.0)
      except subprocess.TimeoutExpired:
        pass
      # Always send SIGKILL to the process group even if `proc` exited on
      # SIGTERM so lingering child processes cannot hold stdout/stderr open.
      try:
        os.killpg(pgid, signal.SIGKILL)
      except OSError:
        pass
      if proc.poll() is None:
        try:
          proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
          pass
  if proc.poll() is None:
    try:
      proc.terminate()
      proc.wait(timeout=1.5)
    except (OSError, subprocess.TimeoutExpired):
      try:
        proc.kill()
        proc.wait(timeout=1.5)
      except (OSError, subprocess.TimeoutExpired):
        pass


def _close_proc_pipes(
    proc: subprocess.Popen[Any],
    *,
    close_stdout: bool = True,
    close_stderr: bool = True,
) -> None:
  """Closes child pipes only when their drain threads are no longer active."""
  for pipe, allow in (
      (proc.stdout, close_stdout),
      (proc.stderr, close_stderr),
  ):
    if pipe is not None and allow:
      try:
        pipe.close()
      except OSError:
        pass


def _default_pip_idle_stall_timeout_s(*, platform: str | None = None) -> float:
  """Returns default pip idle-stall timeout (`90s` on macOS, `45s` elsewhere)."""
  eff_platform = sys.platform if platform is None else platform
  if eff_platform == "darwin":
    return DEFAULT_MACOS_PIP_IDLE_STALL_TIMEOUT_S
  return DEFAULT_PIP_IDLE_STALL_TIMEOUT_S


def _resolve_installer_cache_dir(
    *,
    use_uv: bool,
    is_windows: bool,
    env: Mapping[str, str],
    platform: str | None = None,
) -> pathlib.Path | None:
  """Resolves the active `pip` or `uv` cache directory without creating it."""
  eff_platform = sys.platform if platform is None else platform
  if use_uv:
    explicit_uv = str(env.get("UV_CACHE_DIR") or "").strip()
    if explicit_uv:
      return pathlib.Path(explicit_uv).expanduser()
    if is_windows:
      local_app = str(env.get("LOCALAPPDATA") or "").strip()
      return pathlib.Path(local_app) / "uv" / "cache" if local_app else None
    if eff_platform == "darwin":
      return pathlib.Path.home() / "Library" / "Caches" / "uv"
    xdg_cache = str(env.get("XDG_CACHE_HOME") or "").strip()
    base = (
        pathlib.Path(xdg_cache).expanduser()
        if xdg_cache
        else pathlib.Path.home() / ".cache"
    )
    return base / "uv"

  explicit_pip = str(env.get("PIP_CACHE_DIR") or "").strip()
  if explicit_pip:
    return pathlib.Path(explicit_pip).expanduser()
  if is_windows:
    local_app = str(env.get("LOCALAPPDATA") or "").strip()
    return pathlib.Path(local_app) / "pip" / "Cache" if local_app else None
  if eff_platform == "darwin":
    return pathlib.Path.home() / "Library" / "Caches" / "pip"
  xdg_cache = str(env.get("XDG_CACHE_HOME") or "").strip()
  base = (
      pathlib.Path(xdg_cache).expanduser()
      if xdg_cache
      else pathlib.Path.home() / ".cache"
  )
  return base / "pip"


def _scan_dir_activity_bounded(
    directory: pathlib.Path,
    *,
    max_entries: int,
    max_mtime_ns: int,
    total_bytes: int,
) -> tuple[int, int]:
  """Samples `(max_mtime_ns, total_bytes)` for `directory` in bounded O(1) work."""
  try:
    dir_stat = directory.stat()
  except OSError:
    return max_mtime_ns, total_bytes
  max_mtime_ns = max(max_mtime_ns, int(dir_stat.st_mtime_ns))
  try:
    with os.scandir(directory) as entries:
      for count, entry in enumerate(entries):
        if count >= max_entries:
          break
        try:
          st = entry.stat(follow_symlinks=False)
        except OSError:
          continue
        max_mtime_ns = max(max_mtime_ns, int(st.st_mtime_ns))
        if entry.is_file(follow_symlinks=False):
          total_bytes += max(0, int(st.st_size))
  except OSError:
    pass
  return max_mtime_ns, total_bytes


def _scan_cache_tree_activity_bounded(
    cache_dir: pathlib.Path,
    *,
    max_depth: int = _MAX_FS_PROBE_CACHE_DEPTH,
    max_dirs: int = _MAX_FS_PROBE_CACHE_DIRS,
    max_entries: int = _MAX_FS_PROBE_CACHE_ENTRIES,
    max_children: int = _MAX_FS_PROBE_CACHE_CHILDREN,
    max_mtime_ns: int = 0,
    total_bytes: int = 0,
    min_file_mtime_ns: int = 0,
    rotate_offset: int = 0,
    hot_dirs: dict[pathlib.Path, None] | None = None,
    seen_file_sizes: dict[str, int] | None = None,
) -> tuple[int, int]:
  """Walks `cache_dir` up to `max_depth` with strict dir/entry caps.

  Inspects up to `max_children` entries per directory (default 256, covering
  pip's full `00`..`ff` sharded buckets in `wheels/` and `http-v2/`). Always
  visits `cache_dir` root first, then LRU-pinned `hot_dirs`, then newly
  modified subtrees (`mtime >= min_file_mtime_ns`), while older pre-existing
  buckets rotate across polls via `rotate_offset`. When `seen_file_sizes` is
  provided, accumulates only monotonic per-file high-water byte growth so
  LRU eviction and re-discovery of unchanged files never fabricate progress.

  Args:
    cache_dir: Root installer cache directory to inspect.
    max_depth: Maximum subdirectory depth below `cache_dir` to descend.
    max_dirs: Maximum total directories to open with `os.scandir`.
    max_entries: Maximum total directory entries to stat across the walk.
    max_children: Maximum entries inspected per individual directory.
    max_mtime_ns: Running maximum file/directory mtime in nanoseconds.
    total_bytes: Running sum of observed regular-file sizes in bytes.
    min_file_mtime_ns: When positive, only counts regular-file bytes and updates
      `max_mtime_ns` for entries with `st_mtime_ns >= min_file_mtime_ns` so
      rotating sweeps across old cache shards never fabricate progress.
    rotate_offset: Non-negative per-poll offset rotating traversal order across
      pre-existing sibling subdirectories (`mtime < min_file_mtime_ns`).
    hot_dirs: Optional bounded LRU-ordered dict of recently active cache
      directories re-checked right after `cache_dir` on subsequent polls.
    seen_file_sizes: Optional bounded map of file path to highest observed size
      in bytes; when supplied, only positive per-file byte deltas are added to
      `total_bytes` so repeated polls remain strictly monotonic.

  Returns:
    Updated `(max_mtime_ns, total_bytes)` pair across visited cache entries.
  """
  try:
    root_stat = cache_dir.stat()
  except OSError:
    return max_mtime_ns, total_bytes
  root_mtime_ns = int(root_stat.st_mtime_ns)
  if min_file_mtime_ns <= 0 or root_mtime_ns >= min_file_mtime_ns:
    max_mtime_ns = max(max_mtime_ns, root_mtime_ns)

  # Heap tuple: (tier, primary_key, depth, seq, path).
  # tier 0 (key 0): cache_dir root — always visited first so a busy hot_dir can
  #   never starve discovery of sibling cache subtrees (`wheels/`, `http-v2/`).
  # tier 0 (key 1): LRU-pinned hot dirs at their true relative depth.
  # tier 1: newly modified dirs (newest mtime_ns first).
  # tier 2: older pre-existing dirs (rotated by rotate_offset across polls).
  heap: list[tuple[int, int, int, int, pathlib.Path]] = [
      (0, 0, 0, 0, cache_dir)
  ]
  seq = 1
  if hot_dirs:
    for hdir in list(hot_dirs):
      try:
        if hdir.is_symlink() or not hdir.is_dir():
          hot_dirs.pop(hdir, None)
          continue
        rel_depth = len(hdir.relative_to(cache_dir).parts)
      except (OSError, ValueError):
        hot_dirs.pop(hdir, None)
        continue
      heapq.heappush(heap, (0, 1, min(rel_depth, max_depth), seq, hdir))
      seq += 1

  visited_dirs: set[pathlib.Path] = set()
  dirs_visited = 0
  entries_visited = 0
  while heap and dirs_visited < max_dirs and entries_visited < max_entries:
    _, _, depth, _, current_dir = heapq.heappop(heap)
    if current_dir in visited_dirs:
      continue
    visited_dirs.add(current_dir)
    dirs_visited += 1
    stale_subdirs: list[tuple[str, pathlib.Path]] = []
    dir_had_new_bytes = False
    try:
      with os.scandir(current_dir) as entries:
        for count, entry in enumerate(entries):
          if count >= max_children or entries_visited >= max_entries:
            break
          entries_visited += 1
          try:
            st = entry.stat(follow_symlinks=False)
          except OSError:
            continue
          entry_mtime_ns = int(st.st_mtime_ns)
          is_recent = (
              min_file_mtime_ns <= 0 or entry_mtime_ns >= min_file_mtime_ns
          )
          if is_recent:
            max_mtime_ns = max(max_mtime_ns, entry_mtime_ns)
          if entry.is_file(follow_symlinks=False):
            if is_recent:
              file_size = max(0, int(st.st_size))
              if seen_file_sizes is not None:
                prev_size = seen_file_sizes.get(entry.path)
                if prev_size is None:
                  if len(seen_file_sizes) < _MAX_FS_PROBE_TRACKED_FILES:
                    seen_file_sizes[entry.path] = file_size
                    total_bytes += file_size
                    dir_had_new_bytes = True
                elif file_size > prev_size:
                  seen_file_sizes[entry.path] = file_size
                  total_bytes += file_size - prev_size
                  dir_had_new_bytes = True
              else:
                total_bytes += file_size
                if min_file_mtime_ns > 0:
                  dir_had_new_bytes = True
          elif depth < max_depth and entry.is_dir(follow_symlinks=False):
            child_path = pathlib.Path(entry.path)
            if is_recent:
              heapq.heappush(
                  heap, (1, -entry_mtime_ns, depth + 1, seq, child_path)
              )
              seq += 1
            else:
              stale_subdirs.append((entry.name, child_path))
    except OSError:
      continue
    if dir_had_new_bytes and hot_dirs is not None and current_dir != cache_dir:
      hot_dirs.pop(current_dir, None)
      if len(hot_dirs) >= _MAX_FS_PROBE_HOT_DIRS:
        hot_dirs.pop(next(iter(hot_dirs)))
      hot_dirs[current_dir] = None
    if stale_subdirs:
      stale_subdirs.sort(key=lambda item: item[0])
      n_stale = len(stale_subdirs)
      offset = rotate_offset % n_stale if rotate_offset > 0 else 0
      for idx, (_, child_path) in enumerate(stale_subdirs):
        rotated_rank = (idx - offset) % n_stale
        heapq.heappush(heap, (2, rotated_rank, depth + 1, seq, child_path))
        seq += 1
  return max_mtime_ns, total_bytes


def _probe_pip_fs_activity(
    venv_dir: pathlib.Path,
    *,
    cache_dir: pathlib.Path | None,
    tmp_dir: pathlib.Path | None,
    is_windows: bool,
) -> tuple[int, int]:
  """Samples bounded `(max_mtime_ns, observed_bytes)` across pip/uv write dirs."""
  max_mtime_ns = 0
  total_bytes = 0

  max_mtime_ns, total_bytes = _scan_dir_activity_bounded(
      venv_dir,
      max_entries=_MAX_FS_PROBE_CHILDREN,
      max_mtime_ns=max_mtime_ns,
      total_bytes=total_bytes,
  )
  if is_windows:
    site_packages = venv_dir / "Lib" / "site-packages"
    max_mtime_ns, total_bytes = _scan_dir_activity_bounded(
        site_packages,
        max_entries=_MAX_FS_PROBE_CHILDREN,
        max_mtime_ns=max_mtime_ns,
        total_bytes=total_bytes,
    )
  else:
    lib_dir = venv_dir / "lib"
    try:
      with os.scandir(lib_dir) as entries:
        for count, entry in enumerate(entries):
          if count >= _MAX_FS_PROBE_CACHE_SUBDIRS:
            break
          if entry.name.startswith("python") and entry.is_dir(
              follow_symlinks=False
          ):
            max_mtime_ns, total_bytes = _scan_dir_activity_bounded(
                pathlib.Path(entry.path) / "site-packages",
                max_entries=_MAX_FS_PROBE_CHILDREN,
                max_mtime_ns=max_mtime_ns,
                total_bytes=total_bytes,
            )
            break
    except OSError:
      pass

  if cache_dir is not None:
    max_mtime_ns, total_bytes = _scan_cache_tree_activity_bounded(
        cache_dir,
        max_mtime_ns=max_mtime_ns,
        total_bytes=total_bytes,
    )

  if tmp_dir is not None:
    try:
      with os.scandir(tmp_dir) as entries:
        matched = 0
        for count, entry in enumerate(entries):
          if (
              count >= _MAX_FS_PROBE_TEMP_SCAN
              or matched >= _MAX_FS_PROBE_TEMP_MATCHES
          ):
            break
          if not entry.name.startswith(_PIP_TEMP_ACTIVITY_PREFIXES):
            continue
          matched += 1
          try:
            st = entry.stat(follow_symlinks=False)
          except OSError:
            continue
          max_mtime_ns = max(max_mtime_ns, int(st.st_mtime_ns))
          if entry.is_file(follow_symlinks=False):
            total_bytes += max(0, int(st.st_size))
          elif entry.is_dir(follow_symlinks=False):
            max_mtime_ns, total_bytes = _scan_dir_activity_bounded(
                pathlib.Path(entry.path),
                max_entries=_MAX_FS_PROBE_CHILDREN,
                max_mtime_ns=max_mtime_ns,
                total_bytes=total_bytes,
            )
    except OSError:
      pass

  return max_mtime_ns, total_bytes


def _build_pip_activity_probe(
    venv_dir: pathlib.Path,
    *,
    use_uv: bool,
    is_windows: bool,
    env: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> Callable[[], tuple[int, int]]:
  """Builds a bounded filesystem activity probe for pip/uv download progress."""
  eff_env = os.environ if env is None else env
  cache_dir = _resolve_installer_cache_dir(
      use_uv=use_uv, is_windows=is_windows, env=eff_env, platform=platform
  )
  tmp_raw = (
      str(eff_env.get("TMPDIR") or "").strip()
      or str(eff_env.get("TEMP") or "").strip()
      or str(eff_env.get("TMP") or "").strip()
  )
  tmp_dir: pathlib.Path | None
  if tmp_raw:
    tmp_dir = pathlib.Path(tmp_raw)
  else:
    try:
      tmp_dir = pathlib.Path(tempfile.gettempdir())
    except OSError:
      tmp_dir = None

  min_cache_mtime_ns = max(0, time.time_ns() - 5_000_000_000)
  hot_dirs: dict[pathlib.Path, None] = {}
  seen_file_sizes: dict[str, int] = {}
  cum_cache_bytes = [0]
  poll_epoch = [0]

  def _probe() -> tuple[int, int]:
    rotate_offset = poll_epoch[0] * _FS_PROBE_CACHE_ROTATE_STRIDE
    poll_epoch[0] += 1
    non_cache_mtime, non_cache_bytes = _probe_pip_fs_activity(
        venv_dir,
        cache_dir=None,
        tmp_dir=tmp_dir,
        is_windows=is_windows,
    )
    if cache_dir is not None:
      cache_mtime, new_cum_cache_bytes = _scan_cache_tree_activity_bounded(
          cache_dir,
          max_mtime_ns=non_cache_mtime,
          total_bytes=cum_cache_bytes[0],
          min_file_mtime_ns=min_cache_mtime_ns,
          rotate_offset=rotate_offset,
          hot_dirs=hot_dirs,
          seen_file_sizes=seen_file_sizes,
      )
      cum_cache_bytes[0] = new_cum_cache_bytes
      return cache_mtime, non_cache_bytes + cum_cache_bytes[0]
    return non_cache_mtime, non_cache_bytes

  return _probe


def _run_subprocess_with_activity_watchdog(
    cmd: Sequence[str],
    *,
    timeout_s: float,
    idle_stall_timeout_s: float | None = DEFAULT_PIP_IDLE_STALL_TIMEOUT_S,
    max_active_timeout_s: float | None = None,
    active_extension_step_s: float = DEFAULT_PIP_ACTIVE_EXTENSION_STEP_S,
    activity_probe_fn: Callable[[], tuple[int, int]] | None = None,
    env: Mapping[str, str] | None = None,
    win_kwargs: Mapping[str, Any] | None = None,
    phase_label: str = "",
    sleep_wake_stats: dict[str, float] | None = None,
) -> subprocess.CompletedProcess[str]:
  """Runs a pip/uv subprocess with CPU/IO/output liveness monitoring.

  Aborts provably wedged zero-activity stalls after `idle_stall_timeout_s` and
  repeating output spins immediately. When `max_active_timeout_s` exceeds
  `timeout_s`, extends the working deadline in `active_extension_step_s`
  increments up to `max_active_timeout_s` only while OS process-tree counters
  or bounded download/install filesystem probes prove active forward progress
  (advancing I/O, downloaded/unpacked bytes, non-repeating output, or CPU when
  per-process I/O counters are unavailable), never extending blindly when
  unhealthy or unmonitored.

  Args:
    cmd: Command and arguments to execute.
    timeout_s: Base working-time timeout in seconds.
    idle_stall_timeout_s: Zero-activity stall abort threshold in seconds (`None`
      or `<= 0` disables idle-stall abort).
    max_active_timeout_s: Optional hard safety ceiling in seconds when active
      progress is proven by `ProcessTreeActivityMonitor`.
    active_extension_step_s: Working-time increment per proven-healthy grace
      extension.
    activity_probe_fn: Optional bounded callback returning `(max_mtime_ns,
      observed_bytes)` across installer download/install dirs so silent wheel
      downloads (`--progress-bar off`) report real progress.
    env: Optional environment mapping for the child process.
    win_kwargs: Optional Windows `Popen` flags (e.g. `CREATE_NO_WINDOW`).
    phase_label: Human-readable setup phase label for progress and logs.
    sleep_wake_stats: Optional mutable dict tracking cumulative wake events
      (`events`) and wall seconds asleep (`total_wall_s`).

  Returns:
    Completed process with captured UTF-8 stdout and stderr.

  Raises:
    _PipStallTimeoutError: When the process tree makes zero CPU/IO/output
      progress for `idle_stall_timeout_s` or enters a repeating output spin.
    subprocess.TimeoutExpired: When `timeout_s` expires without proven healthy
      progress, or when `max_active_timeout_s` is reached.
  """
  popen_kwargs: dict[str, Any] = dict(win_kwargs or {})
  if env is not None:
    popen_kwargs["env"] = dict(env)
  if os.name != "nt":
    popen_kwargs.setdefault("start_new_session", True)
  proc = subprocess.Popen(
      list(cmd),
      stdin=subprocess.DEVNULL,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      **popen_kwargs,
  )
  out_chunks: list[str] = []
  err_chunks: list[str] = []
  byte_counts = [0, 0]
  stream_lock = threading.Lock()

  def _drain(stream: Any, chunks: list[str], idx: int) -> None:
    if stream is None:
      return
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    read_fn = getattr(stream, "read1", stream.read)
    try:
      while True:
        raw = read_fn(4096)
        if not raw:
          break
        text = (
            decoder.decode(raw, final=False)
            if isinstance(raw, (bytes, bytearray))
            else str(raw)
        )
        with stream_lock:
          byte_counts[idx] += len(raw)
          if text:
            chunks.append(text)
            if len(chunks) > 256:
              merged = "".join(chunks)[-32768:]
              chunks[:] = [merged]
      tail = decoder.decode(b"", final=True)
      if tail:
        with stream_lock:
          chunks.append(tail)
    except (OSError, ValueError):
      pass

  t_out = threading.Thread(
      target=_drain, args=(proc.stdout, out_chunks, 0), daemon=True
  )
  t_err = threading.Thread(
      target=_drain, args=(proc.stderr, err_chunks, 1), daemon=True
  )
  t_out.start()
  t_err.start()

  liveness_mod = getattr(_static_os_tools, "_process_liveness", None)
  eff_idle = (
      float(idle_stall_timeout_s)
      if idle_stall_timeout_s is not None and float(idle_stall_timeout_s) > 0.0
      else None
  )
  t0 = _unbiased_working_clock_s()
  prev_wall_t = time.time()
  prev_work_t = t0
  last_progress_report_t = t0
  progress_label = phase_label or "CAD packages"
  report_progress_fn = (
      getattr(liveness_mod, "report_active_progress", None)
      if liveness_mod is not None
      else None
  )
  detect_sleep_fn = (
      getattr(liveness_mod, "detect_sleep_wake_gap", None)
      if liveness_mod is not None
      else None
  )
  base_timeout_s = max(1.0, float(timeout_s))
  deadline = t0 + base_timeout_s
  if (
      max_active_timeout_s is not None
      and math.isfinite(float(max_active_timeout_s))
      and float(max_active_timeout_s) > base_timeout_s
  ):
    hard_deadline = t0 + float(max_active_timeout_s)
  else:
    hard_deadline = deadline
  ext_step_s = max(1.0, float(active_extension_step_s))
  mon: Any = None
  sample_activity_fn: Any = None
  if liveness_mod is not None and eff_idle is not None:
    mon = liveness_mod.ProcessTreeActivityMonitor(
        engine="pip",
        root_pid=int(proc.pid),
        idle_stall_timeout_s=eff_idle,
        started_mono=t0,
    )
    sample_activity_fn = liveness_mod.sample_process_tree_activity
  last_sample_t = t0
  prev_ext_io = 0
  prev_ext_out = 0
  prev_ext_cpu = 0.0
  prev_ext_fs_bytes = 0
  last_spin_io = 0
  last_fs_mtime_ns = 0
  last_fs_bytes = 0
  cum_fs_bytes = 0
  io_activity_mtime = 0.0

  def _terminate_and_collect() -> tuple[str, str]:
    _reap_subprocess_tree(proc)
    t_out.join(timeout=1.5)
    t_err.join(timeout=1.5)
    with stream_lock:
      return "".join(out_chunks), "".join(err_chunks)

  def _record_and_check_stall(now_t: float) -> tuple[dict[str, Any], int]:
    nonlocal last_spin_io, last_fs_mtime_ns, last_fs_bytes, cum_fs_bytes
    nonlocal io_activity_mtime
    with stream_lock:
      out_b = byte_counts[0]
      err_b = byte_counts[1]
      total_out_bytes = out_b + err_b
      out_tail = "".join(out_chunks)[-4096:]
      err_tail = "".join(err_chunks)[-4096:]
    raw_sample = sample_activity_fn(int(proc.pid))
    if isinstance(raw_sample, Mapping):
      cur_sample_io = int(raw_sample.get("io_total_bytes") or 0)
      if cur_sample_io > last_spin_io:
        last_spin_io = cur_sample_io
        io_activity_mtime = now_t
    if activity_probe_fn is not None:
      try:
        fs_mtime_ns, fs_bytes = activity_probe_fn()
      except OSError:
        fs_mtime_ns, fs_bytes = last_fs_mtime_ns, last_fs_bytes
      if fs_bytes > last_fs_bytes:
        cum_fs_bytes += fs_bytes - last_fs_bytes
        io_activity_mtime = now_t
      if fs_mtime_ns > last_fs_mtime_ns:
        last_fs_mtime_ns = fs_mtime_ns
        io_activity_mtime = now_t
      last_fs_bytes = fs_bytes
    snap = mon.record_sample(
        raw_sample,
        output_bytes=total_out_bytes,
        extra_activity_mtime=io_activity_mtime,
        output_tail=(out_tail, err_tail),
        output_stream_bytes=(out_b, err_b),
        now_mono=now_t,
    )
    if snap.get("state") in ("idle_stalled", "output_spin_stalled") or bool(
        snap.get("stall_reason")
    ):
      out_s, err_s = _terminate_and_collect()
      raise _PipStallTimeoutError(
          cmd=list(cmd),
          timeout=round(max(base_timeout_s, now_t - t0), 1),
          idle_stall_s=float(snap.get("idle_streak_s") or eff_idle or 0.0),
          stall_reason=str(snap.get("stall_reason") or ""),
          stall_message=str(snap.get("stall_message") or ""),
          output=out_s,
          stderr=err_s,
      )
    return snap, total_out_bytes

  try:
    if mon is not None:
      if activity_probe_fn is not None:
        try:
          last_fs_mtime_ns, last_fs_bytes = activity_probe_fn()
        except OSError:
          last_fs_mtime_ns, last_fs_bytes = 0, 0
      init_raw = sample_activity_fn(int(proc.pid))
      if isinstance(init_raw, Mapping):
        last_spin_io = int(init_raw.get("io_total_bytes") or 0)
      init_snap = mon.record_sample(
          init_raw,
          output_bytes=0,
          now_mono=t0,
      )
      if isinstance(init_snap, Mapping):
        prev_ext_io = int(init_snap.get("io_total_bytes") or 0)
        prev_ext_cpu = float(init_snap.get("cpu_time_s") or 0.0)
        last_spin_io = max(last_spin_io, prev_ext_io)

    poll_s = (
        min(0.5, max(0.05, eff_idle / 4.0)) if eff_idle is not None else 0.5
    )
    while True:
      now = _unbiased_working_clock_s()
      now_wall = time.time()
      if callable(detect_sleep_fn):
        sleep_gap_s = float(
            detect_sleep_fn(
                prev_wall_t,
                prev_work_t,
                now_wall_s=now_wall,
                now_work_s=now,
            )
        )
      else:
        sleep_gap_s = 0.0
      prev_wall_t = now_wall
      prev_work_t = now
      if sleep_gap_s > 0.0:
        logging.info(
            "System sleep/wake detected during %s (~%.1fs asleep); resetting"
            " idle-stall timer and preserving awake budget.",
            progress_label,
            sleep_gap_s,
        )
        if mon is not None and hasattr(mon, "record_sleep_wake"):
          mon.record_sleep_wake(sleep_gap_s=sleep_gap_s, now_mono=now)
        if sleep_wake_stats is not None:
          sleep_wake_stats["events"] = sleep_wake_stats.get("events", 0.0) + 1.0
          sleep_wake_stats["total_wall_s"] = round(
              sleep_wake_stats.get("total_wall_s", 0.0) + sleep_gap_s, 1
          )
        if callable(report_progress_fn):
          report_progress_fn(
              f"Resumed {progress_label} after system wake (~{sleep_gap_s:.0f}s"
              " asleep)"
          )
        last_sample_t = now
      if proc.poll() is not None:
        break
      if now >= deadline:
        if mon is not None and now < hard_deadline:
          last_sample_t = now
          snap, cur_out_bytes = _record_and_check_stall(now)
          cur_io = int(snap.get("io_total_bytes") or 0)
          cur_cpu = float(snap.get("cpu_time_s") or 0.0)
          idle_s = float(snap.get("idle_streak_s") or 0.0)
          max_healthy_idle_s = eff_idle if eff_idle is not None else 15.0
          io_progressed = (
              cur_io - prev_ext_io >= _MIN_ACTIVE_EXTENSION_IO_DELTA_BYTES
          )
          out_progressed = cur_out_bytes > prev_ext_out
          cpu_progressed = (
              cur_io == 0
              and cur_cpu - prev_ext_cpu >= _MIN_ACTIVE_EXTENSION_CPU_DELTA_S
          )
          fs_progressed = (
              cum_fs_bytes - prev_ext_fs_bytes
              >= _MIN_ACTIVE_EXTENSION_IO_DELTA_BYTES
          )
          is_healthy_active = (
              bool(snap.get("metrics_available"))
              and snap.get("state") in ("computing", "idle_suspected")
              and not snap.get("stall_reason")
              and idle_s < max_healthy_idle_s
              and (
                  io_progressed
                  or out_progressed
                  or cpu_progressed
                  or fs_progressed
              )
          )
          if is_healthy_active:
            prev_ext_io = cur_io
            prev_ext_out = cur_out_bytes
            prev_ext_cpu = cur_cpu
            prev_ext_fs_bytes = cum_fs_bytes
            deadline = min(hard_deadline, now + ext_step_s)
            io_mib = max(cur_io, cum_fs_bytes) / (1024.0 * 1024.0)
            new_budget_s = round(deadline - t0, 1)
            logging.info(
                "Extending %s active budget to %.1fs (healthy progress:"
                " io=%.1f MiB, cpu=%.1fs, out=%d B).",
                progress_label,
                new_budget_s,
                io_mib,
                cur_cpu,
                cur_out_bytes,
            )
            if callable(report_progress_fn):
              report_progress_fn(
                  f"Installing {progress_label} (healthy — {io_mib:.1f} MiB"
                  f" I/O, extending active budget to {new_budget_s:.0f}s)"
              )
            continue
        out_s, err_s = _terminate_and_collect()
        raise subprocess.TimeoutExpired(
            cmd=list(cmd),
            timeout=round(max(base_timeout_s, now - t0), 1),
            output=out_s,
            stderr=err_s,
        )
      if mon is not None and (now - last_sample_t) >= poll_s:
        last_sample_t = now
        snap, _ = _record_and_check_stall(now)
        if (
            callable(report_progress_fn)
            and (now - last_progress_report_t) >= 10.0
        ):
          last_progress_report_t = now
          cur_io = max(int(snap.get("io_total_bytes") or 0), cum_fs_bytes)
          io_mib = cur_io / (1024.0 * 1024.0)
          state_lbl = (
              "healthy, actively installing"
              if snap.get("state") == "computing"
              else str(snap.get("state") or "running")
          )
          report_progress_fn(
              f"Installing {progress_label} ({state_lbl} — {io_mib:.1f} MiB"
              " I/O)"
          )
      time.sleep(min(poll_s, max(0.02, deadline - _unbiased_working_clock_s())))

    # Reap any lingering process-group descendants that inherited stdout/stderr
    # so drain threads do not stall waiting for EOF after `proc` exits.
    if os.name != "nt" and proc.pid and popen_kwargs.get("start_new_session"):
      try:
        os.killpg(int(proc.pid), signal.SIGKILL)
      except OSError:
        pass
    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    if t_out.is_alive() or t_err.is_alive():
      _reap_subprocess_tree(proc)
      t_out.join(timeout=1.0)
      t_err.join(timeout=1.0)
    with stream_lock:
      out_text = "".join(out_chunks)
      err_text = "".join(err_chunks)
    return subprocess.CompletedProcess(
        args=list(cmd),
        returncode=int(proc.returncode or 0),
        stdout=out_text,
        stderr=err_text,
    )
  finally:
    if proc.poll() is None or t_out.is_alive() or t_err.is_alive():
      _reap_subprocess_tree(proc)
    t_out.join(timeout=0.2)
    t_err.join(timeout=0.2)
    _close_proc_pipes(
        proc,
        close_stdout=not t_out.is_alive(),
        close_stderr=not t_err.is_alive(),
    )


def _inspect_venv_dir_safety(
    venv_dir: pathlib.Path,
) -> tuple[str, str]:
  """Inspects `venv_dir` via `lstat` without following symlinks.

  Args:
    venv_dir: Candidate virtual environment directory path.

  Returns:
    `(state, detail)` where `state` is one of `"missing"`, `"dangling_symlink"`,
    `"live_symlink"`, `"regular_file"`, `"clearable_venv_dir"`, or
    `"non_venv_dir"`.
  """
  try:
    st = os.lstat(venv_dir)
  except FileNotFoundError:
    return ("missing", "")
  except OSError as exc:
    return ("non_venv_dir", f"Cannot inspect {venv_dir}: {exc}")

  isjunction_fn = getattr(os.path, "isjunction", None)
  is_win_junction = False
  if callable(isjunction_fn):
    try:
      is_win_junction = bool(isjunction_fn(venv_dir))
    except OSError:
      is_win_junction = True
  reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
  is_reparse_point = bool(int(getattr(st, "st_reparse_tag", 0) or 0)) or bool(
      int(getattr(st, "st_file_attributes", 0) or 0) & reparse_attr
  )
  if is_win_junction or (is_reparse_point and not stat.S_ISLNK(st.st_mode)):
    return (
        "live_symlink",
        (
            "Refusing to clear or recreate CAD venv at symlinked or junction"
            f" path {venv_dir} (invalid_venv_path). Point `GEMCAD_OS_VENV` at"
            " a real directory path instead of a symlink or junction."
        ),
    )

  if stat.S_ISLNK(st.st_mode):
    try:
      os.stat(venv_dir)
    except (FileNotFoundError, NotADirectoryError):
      return ("dangling_symlink", "")
    except OSError as exc:
      if exc.errno == errno.ELOOP:
        return ("dangling_symlink", "")
    return (
        "live_symlink",
        (
            "Refusing to clear or recreate CAD venv at symlinked path"
            f" {venv_dir} (invalid_venv_path). Point `GEMCAD_OS_VENV` at a"
            " real directory path instead of a symlink."
        ),
    )

  if not stat.S_ISDIR(st.st_mode):
    return (
        "regular_file",
        (
            "Refusing to create CAD venv over existing non-directory path"
            f" {venv_dir} (invalid_venv_path). Remove the file or choose a"
            " different `GEMCAD_OS_VENV` path."
        ),
    )

  try:
    try:
      os.lstat(venv_dir / "conda-meta")
      is_conda_env = True
    except FileNotFoundError:
      is_conda_env = False
    try:
      cfg_st = os.lstat(venv_dir / "pyvenv.cfg")
      has_pyvenv_cfg = stat.S_ISREG(cfg_st.st_mode)
    except FileNotFoundError:
      has_pyvenv_cfg = False
  except OSError as exc:
    return ("non_venv_dir", f"Cannot inspect {venv_dir}: {exc}")
  if has_pyvenv_cfg and not is_conda_env:
    return ("clearable_venv_dir", "")

  try:
    with os.scandir(venv_dir) as it:
      is_empty = next(it, None) is None
  except OSError as exc:
    return ("non_venv_dir", f"Cannot scan {venv_dir}: {exc}")
  if is_empty:
    return ("clearable_venv_dir", "")
  return (
      "non_venv_dir",
      (
          f"Refusing to run `venv --clear` on non-empty directory {venv_dir}"
          " because it does not look like a Python venv (missing `pyvenv.cfg`"
          " or Conda environment; invalid_venv_path). Choose an empty or"
          " dedicated `GEMCAD_OS_VENV` directory."
      ),
  )


def provision_permissive_python_cad_venv(
    venv_dir: pathlib.Path,
    *,
    core_only: bool = True,
    dry_run: bool = False,
    force: bool = False,
    timeout_s: float = DEFAULT_PY_VENV_SETUP_TIMEOUT_S,
    is_windows: bool | None = None,
    host_python: str = "",
    requirements_lockfile: str = "",
    require_hashes: bool | None = None,
    run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    urlopen_fn: Callable[..., Any] | None = None,
    index_probe_fn: Callable[[str, int, float], Any] | None = None,
    idle_stall_timeout_s: float | None = None,
    platform_name: str | None = None,
    pointer_bits: int | None = None,
) -> tuple[dict[str, Any], str]:
  """Provisions an isolated permissive-only Python CAD venv (Win/macOS/Linux).

  Installs ONLY permissive open-source Python packages (Apache-2.0 / MIT / BSD /
  PSF; `cadquery-ocp` wraps OpenCASCADE under LGPL-2.1 with OCCT exception) into
  `venv_dir` outside `${PLUGIN_ROOT}`. Never installs GPL/AGPL Python bindings
  or external GPL/LGPL desktop CLI apps (`winget`/`apt`/`brew`). All packages
  are pinned to exact versions (`==x.y.z`) without `--upgrade`, and when a
  SHA-256 hash-pinned lockfile is bundled or configured (or `require_hashes` is
  enabled), enforces `--require-hashes` fail-closed.

  Args:
    venv_dir: Validated target virtual environment path outside
      `${PLUGIN_ROOT}`.
    core_only: When True, installs core Build123d + ezdxf + trimesh stack.
    dry_run: When True, returns planned commands without executing subprocesses.
    force: When True, passes `--force-reinstall` to pip.
    timeout_s: Overall timeout budget in seconds.
    is_windows: Optional Windows flag override for cross-OS unit tests.
    host_python: Optional host Python executable override for tests.
    requirements_lockfile: Optional explicit path to a SHA-256 hash-pinned pip
      requirements lockfile; fails closed if missing or invalid.
    require_hashes: Optional override requiring `--require-hashes` with a valid
      lockfile (defaults to `GEMCAD_REQUIRE_PIP_HASHES` env var, or True
      whenever a lockfile is present).
    run_fn: Optional `subprocess.run` callable override for tests.
    urlopen_fn: Optional `urllib.request.urlopen` callable override for tests.
    index_probe_fn: Optional `(host, port, timeout_s)` TCP probe override for
      the PyPI preflight check.
    idle_stall_timeout_s: Optional zero-activity stall abort threshold in
      seconds (defaults to `GEMCAD_PIP_IDLE_STALL_TIMEOUT_S`, or 90s on macOS /
      45s elsewhere).
    platform_name: Optional `sys.platform` override for unit tests.
    pointer_bits: Optional pointer bit width override for unit tests.

  Returns:
    Tuple `(installer_report, setup_error)`.
  """
  win = (os.name == "nt") if is_windows is None else is_windows
  packages = (
      _PERMISSIVE_CORE_PIP_PACKAGES
      if core_only
      else _PERMISSIVE_EXTENDED_PIP_PACKAGES
  )
  abi_reason, abi_detail = _detect_unsupported_cad_platform_abi(
      platform_name=platform_name,
      pointer_bits=pointer_bits,
  )
  if abi_reason:
    remediation = (
        "Prebuilt `cadquery-ocp` / `build123d` wheels require 64-bit Windows,"
        " macOS, or Linux. Switch to a 64-bit desktop host or use Onshape"
        " (`onshape_*`) for cloud CAD."
    )
    return (
        {
            "invoked": True,
            "mode": "permissive_python_venv",
            "dry_run": dry_run,
            "timed_out": False,
            "fast_failed": True,
            "core_only": core_only,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": [],
            "exit_code": 1,
            "error_code": "unsupported_platform_abi",
            "platform_abi": abi_reason,
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
        },
        (
            f"Unsupported platform ABI ({abi_detail};"
            f" unsupported_platform_abi). {remediation}"
        ),
    )
  py_exec = (
      host_python
      or sys.executable
      or solidcraft_bridge.safe_which("python3", which_fn=shutil.which)
      or solidcraft_bridge.safe_which("python", which_fn=shutil.which)
      or ("python" if win else "python3")
  )
  venv_py = _venv_python_path(venv_dir, is_windows=win)
  uv_bin = _find_local_uv_binary()
  only_binary_pkgs = (
      _COMPILED_CORE_ONLY_BINARY_PACKAGES
      if core_only
      else _COMPILED_EXTENDED_ONLY_BINARY_PACKAGES
  )

  env_require_hashes = (
      os.environ.get("GEMCAD_REQUIRE_PIP_HASHES", "").strip().lower()
      in _TRUTHY_PIP_VALUES
  )
  must_require_hashes = (
      env_require_hashes if require_hashes is None else bool(require_hashes)
  )
  lockfile = resolve_cad_venv_requirements_lockfile(
      core_only=core_only, explicit_lockfile=requirements_lockfile
  )
  lockfile_str = str(lockfile) if lockfile is not None else ""
  using_require_hashes = False
  if lockfile is not None:
    lock_ok, lock_err = validate_hash_pinned_requirements_file(lockfile)
    if not lock_ok:
      return (
          {
              "invoked": False,
              "mode": "permissive_python_venv",
              "dry_run": dry_run,
              "timed_out": False,
              "core_only": core_only,
              "venv_dir": str(venv_dir),
              "packages": list(packages),
              "commands": [],
              "exit_code": 1,
              "require_hashes": True,
              "lockfile_path": lockfile_str,
              "copyleft_cli_auto_installed": False,
              "zero_sudo_mode": True,
          },
          (
              "Refusing to install CAD Python packages: invalid hash-pinned"
              f" requirements lockfile ({lock_err})."
          ),
      )
    using_require_hashes = True
  elif must_require_hashes:
    return (
        {
            "invoked": False,
            "mode": "permissive_python_venv",
            "dry_run": dry_run,
            "timed_out": False,
            "core_only": core_only,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": [],
            "exit_code": 1,
            "require_hashes": True,
            "lockfile_path": "",
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
        },
        (
            "Refusing to install CAD Python packages: `--require-hashes` was"
            " requested, but no hash-pinned requirements lockfile was found."
        ),
    )

  venv_dir_state, venv_dir_err = _inspect_venv_dir_safety(venv_dir)
  existing_venv = _is_executable_file(venv_py, is_windows=win)
  try:
    venv_py_is_symlink = venv_py.is_symlink()
  except OSError:
    venv_py_is_symlink = False
  dangling_venv_py = (
      not existing_venv
      and venv_dir_state == "clearable_venv_dir"
      and venv_py_is_symlink
  )
  if dangling_venv_py:
    target_py_ver = None
  elif existing_venv:
    target_py_ver = _probe_python_minor_version(str(venv_py), is_windows=win)
  else:
    target_py_ver = _probe_python_minor_version(py_exec, is_windows=win)
  stale_partial_venv_dir = (
      not existing_venv and venv_dir_state == "clearable_venv_dir"
  )
  create_cmd = (
      [py_exec, "-m", "venv", "--clear", str(venv_dir)]
      if stale_partial_venv_dir
      else [py_exec, "-m", "venv", str(venv_dir)]
  )
  needs_venv_recreate = False
  using_uv_venv = False
  broken_existing_venv = (
      existing_venv and target_py_ver is None
  ) or dangling_venv_py
  unsupported_target_py = target_py_ver is not None and not (
      _CAD_WHEEL_MIN_PYTHON <= target_py_ver <= _CAD_WHEEL_MAX_PYTHON
  )
  if broken_existing_venv or unsupported_target_py:
    compat: tuple[str, tuple[int, int]] | None = None
    host_ver: tuple[int, int] | None = None
    if existing_venv or dangling_venv_py:
      host_ver = _probe_python_minor_version(py_exec, is_windows=win)
      if (
          host_ver is not None
          and _CAD_WHEEL_MIN_PYTHON <= host_ver <= _CAD_WHEEL_MAX_PYTHON
      ):
        compat = (py_exec, host_ver)
    if compat is None:
      compat = _find_compatible_cad_python(is_windows=win)
    uv_downloads = os.environ.get("UV_PYTHON_DOWNLOADS", "").strip().lower()
    if _is_external_mode():
      allow_uv_python_download = (
          uv_downloads not in _UV_DISABLED_DOWNLOAD_VALUES
      )
    else:
      allow_uv_python_download = uv_downloads in _UV_ENABLED_DOWNLOAD_VALUES
    if compat is not None:
      py_exec, _ = compat
      needs_venv_recreate = True
      create_cmd = [py_exec, "-m", "venv", "--clear", str(venv_dir)]
    elif uv_bin and allow_uv_python_download:
      using_uv_venv = True
      needs_venv_recreate = True
      create_cmd = [
          uv_bin,
          "venv",
          "--clear",
          "--python",
          "3.12",
          str(venv_dir),
      ]
    else:
      if win:
        remediation = (
            "Install Python 3.12 (`winget install Python.Python.3.12`) or `uv`"
            " (`winget install astral-sh.uv`), then re-run `gemcad_setup`."
        )
      else:
        remediation = (
            "Install Python 3.12 (`brew install python@3.12` or `apt-get"
            " install python3.12`) or `uv`, then re-run `gemcad_setup`."
        )
      reported_ver = target_py_ver if target_py_ver is not None else host_ver
      if reported_ver is None:
        return (
            {
                "invoked": True,
                "mode": "permissive_python_venv",
                "dry_run": dry_run,
                "timed_out": False,
                "core_only": core_only,
                "venv_dir": str(venv_dir),
                "packages": list(packages),
                "commands": [],
                "exit_code": 1,
                "error_code": "broken_cad_venv",
                "supported_python_range": "3.10-3.13",
                "require_hashes": using_require_hashes,
                "lockfile_path": lockfile_str,
                "copyleft_cli_auto_installed": False,
                "zero_sudo_mode": True,
            },
            (
                f"Existing CAD Python venv at {venv_dir} is broken (its"
                " interpreter could not be probed; broken_cad_venv), and no"
                " compatible Python 3.10-3.13 runtime was found to recreate"
                f" it. {remediation}"
            ),
        )
      ver_str = f"{reported_ver[0]}.{reported_ver[1]}"
      return (
          {
              "invoked": True,
              "mode": "permissive_python_venv",
              "dry_run": dry_run,
              "timed_out": False,
              "core_only": core_only,
              "venv_dir": str(venv_dir),
              "packages": list(packages),
              "commands": [],
              "exit_code": 1,
              "error_code": "unsupported_py_version",
              "python_version": ver_str,
              "supported_python_range": "3.10-3.13",
              "require_hashes": using_require_hashes,
              "lockfile_path": lockfile_str,
              "copyleft_cli_auto_installed": False,
              "zero_sudo_mode": True,
          },
          (
              f"Python {ver_str} has no prebuilt `cadquery-ocp` / `build123d`"
              " wheels (supported: Python 3.10-3.13;"
              f" unsupported_py_version). {remediation}"
          ),
      )

  def _invalid_venv_path_result(
      detail: str, *, cmds: Sequence[list[str]]
  ) -> tuple[dict[str, Any], str]:
    return (
        {
            "invoked": True,
            "mode": "permissive_python_venv",
            "dry_run": dry_run,
            "timed_out": False,
            "core_only": core_only,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": list(cmds),
            "exit_code": 1,
            "error_code": "invalid_venv_path",
            "require_hashes": using_require_hashes,
            "lockfile_path": lockfile_str,
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
        },
        detail,
    )

  if (needs_venv_recreate or not existing_venv) and venv_dir_state in (
      "live_symlink",
      "regular_file",
      "non_venv_dir",
  ):
    return _invalid_venv_path_result(venv_dir_err, cmds=[])

  has_pip_only_index = _has_pip_only_index_config(is_windows=win)
  use_uv_pip = bool(uv_bin) and not has_pip_only_index

  def _build_pip_install_cmd(
      target_pkgs: Sequence[str],
      binary_pkgs: Sequence[str],
      *,
      use_lockfile: bool = False,
      lockfile_override: str = "",
      reinstall_flag: bool | None = None,
  ) -> list[str]:
    effective_reinstall = force if reinstall_flag is None else reinstall_flag
    effective_lockfile = lockfile_override or lockfile_str
    bin_flags: list[str] = []
    for pkg_name in binary_pkgs:
      bin_flags.extend(["--only-binary", pkg_name])
    if use_uv_pip:
      cmd = [
          uv_bin,
          "pip",
          "install",
          "--python",
          str(venv_py),
          *bin_flags,
      ]
      if use_lockfile:
        cmd.extend(["--require-hashes", "-r", effective_lockfile])
        if effective_reinstall:
          cmd.append("--reinstall")
      else:
        if effective_reinstall:
          cmd.append("--reinstall")
        cmd.extend(target_pkgs)
      return cmd
    cmd = [
        str(venv_py),
        "-m",
        "pip",
        "install",
        "--prefer-binary",
        *bin_flags,
        "--no-input",
        "--disable-pip-version-check",
        "--progress-bar",
        "off",
        "--timeout",
        str(DEFAULT_PIP_CLIENT_TIMEOUT_S),
        "--retries",
        str(DEFAULT_PIP_CLIENT_RETRIES),
    ]
    if use_lockfile:
      cmd.extend(["--require-hashes", "-r", effective_lockfile])
      if effective_reinstall:
        cmd.append("--force-reinstall")
    else:
      if effective_reinstall:
        cmd.append("--force-reinstall")
      cmd.extend(target_pkgs)
    return cmd

  pip_cmd = _build_pip_install_cmd(
      packages, only_binary_pkgs, use_lockfile=using_require_hashes
  )

  if dry_run:
    return (
        {
            "invoked": True,
            "mode": "permissive_python_venv",
            "dry_run": True,
            "timed_out": False,
            "core_only": core_only,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": [create_cmd, pip_cmd],
            "exit_code": 0,
            "require_hashes": using_require_hashes,
            "lockfile_path": lockfile_str,
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
        },
        "",
    )

  win_kwargs = _subprocess_no_window_kwargs(is_windows=win)
  executed_cmds: list[list[str]] = []
  stdout_chunks: list[str] = []
  stderr_chunks: list[str] = []
  start_work_t = _unbiased_working_clock_s()
  deadline = start_work_t + max(5.0, float(timeout_s))
  total_max_active_s = _resolve_pip_max_active_timeout_s(float(timeout_s))
  hard_active_deadline = (
      start_work_t + total_max_active_s
      if total_max_active_s is not None
      else None
  )

  default_idle_stall_s = _default_pip_idle_stall_timeout_s()
  liveness_mod = getattr(_static_os_tools, "_process_liveness", None)
  resolve_stall_fn = getattr(
      liveness_mod, "resolve_optional_stall_timeout", None
  )
  if callable(resolve_stall_fn):
    eff_idle_stall_s: float | None = resolve_stall_fn(
        idle_stall_timeout_s,
        "GEMCAD_PIP_IDLE_STALL_TIMEOUT_S",
        default_idle_stall_s,
        minimum_s=0.1,
    )
  elif idle_stall_timeout_s is not None:
    eff_idle_stall_s = (
        max(0.1, float(idle_stall_timeout_s))
        if float(idle_stall_timeout_s) > 0.0
        else None
    )
  else:
    raw_idle_env = os.environ.get("GEMCAD_PIP_IDLE_STALL_TIMEOUT_S", "").strip()
    if raw_idle_env.lower() in ("0", "off", "false", "none", "disabled"):
      eff_idle_stall_s = None
    elif raw_idle_env:
      try:
        parsed_idle = float(raw_idle_env)
        eff_idle_stall_s = max(0.1, parsed_idle) if parsed_idle > 0.0 else None
      except ValueError:
        eff_idle_stall_s = default_idle_stall_s
    else:
      eff_idle_stall_s = default_idle_stall_s
  pip_activity_probe = _build_pip_activity_probe(
      venv_dir, use_uv=use_uv_pip, is_windows=win
  )

  if run_fn is None or index_probe_fn is not None:
    index_ok, index_err = _check_pypi_index_preflight(
        is_windows=win, use_uv=use_uv_pip, probe_fn=index_probe_fn
    )
    if not index_ok:
      return (
          {
              "invoked": True,
              "mode": "permissive_python_venv",
              "dry_run": False,
              "timed_out": False,
              "fast_failed": True,
              "core_only": core_only,
              "venv_dir": str(venv_dir),
              "packages": list(packages),
              "commands": [],
              "exit_code": 1,
              "error_code": "pip_network_error",
              "require_hashes": using_require_hashes,
              "lockfile_path": lockfile_str,
              "copyleft_cli_auto_installed": False,
              "zero_sudo_mode": True,
              "stdout": "",
              "stderr": index_err,
          },
          f"Package index preflight failed: {index_err}",
      )

  def _pip_step_budget_s(
      min_required_s: float = 0.0,
  ) -> tuple[float, float | None, float]:
    """Returns `(step_budget_s, rem_active_s, now_t)` for extendable steps."""
    now_t = _unbiased_working_clock_s()
    rem_base = deadline - now_t
    if (
        run_fn is None
        and eff_idle_stall_s is not None
        and hard_active_deadline is not None
    ):
      rem_active = hard_active_deadline - now_t
      if rem_base < max(5.0, min_required_s) and rem_active >= min_required_s:
        return (
            min(DEFAULT_PIP_ACTIVE_EXTENSION_STEP_S, rem_active),
            rem_active,
            now_t,
        )
      return rem_base, rem_active, now_t
    return rem_base, None, now_t

  sleep_wake_stats: dict[str, float] = {"events": 0.0, "total_wall_s": 0.0}
  active_phase = "venv_create"

  def _attach_sleep_wake_stats(target_report: dict[str, Any]) -> None:
    if sleep_wake_stats.get("events", 0.0) > 0.0:
      target_report["sleep_wake_events"] = int(sleep_wake_stats["events"])
      target_report["sleep_wake_wall_s"] = round(
          sleep_wake_stats.get("total_wall_s", 0.0), 1
      )

  def _run_step(
      cmd: list[str],
      step_timeout: float,
      *,
      allow_active_extension: bool = False,
  ) -> subprocess.CompletedProcess[str]:
    if allow_active_extension:
      remaining, rem_active_s, now_t = _pip_step_budget_s(0.0)
    else:
      now_t = _unbiased_working_clock_s()
      remaining = deadline - now_t
      rem_active_s = None
    if remaining <= 0.0:
      reported_elapsed_s = max(timeout_s, now_t - start_work_t)
      raise subprocess.TimeoutExpired(
          cmd=cmd,
          timeout=round(reported_elapsed_s, 1),
          output="\n".join(stdout_chunks),
          stderr="\n".join(stderr_chunks),
      )
    executed_cmds.append(cmd)
    eff_step_t = min(max(5.0, step_timeout), max(1.0, remaining))
    step_env: dict[str, str] | None = None
    if use_uv_pip and cmd and os.path.basename(cmd[0]).lower().startswith("uv"):
      step_env = dict(os.environ)
      step_env.setdefault("UV_HTTP_TIMEOUT", str(DEFAULT_UV_HTTP_TIMEOUT_S))
    if run_fn is None:
      max_active_s: float | None = None
      if rem_active_s is not None and rem_active_s > eff_step_t:
        max_active_s = rem_active_s
      return _run_subprocess_with_activity_watchdog(
          cmd,
          timeout_s=eff_step_t,
          idle_stall_timeout_s=eff_idle_stall_s,
          max_active_timeout_s=max_active_s,
          activity_probe_fn=pip_activity_probe,
          env=step_env,
          win_kwargs=win_kwargs,
          phase_label=active_phase,
          sleep_wake_stats=sleep_wake_stats,
      )
    run_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "timeout": eff_step_t,
        "check": False,
        **win_kwargs,
    }
    if step_env is not None:
      run_kwargs["env"] = step_env
    return run_fn(cmd, **run_kwargs)

  def _with_no_cache_flag(cmd: list[str]) -> list[str]:
    flag = "--no-cache" if use_uv_pip else "--no-cache-dir"
    if flag in cmd:
      return list(cmd)
    out = list(cmd)
    try:
      idx = out.index("install") + 1
      out.insert(idx, flag)
    except ValueError:
      out.append(flag)
    return out

  def _run_pip_install_with_cache_retry(
      cmd: list[str], step_timeout: float, *, phase: str
  ) -> tuple[subprocess.CompletedProcess[str], bool]:
    nonlocal active_phase
    active_phase = phase
    sleep_before = sleep_wake_stats.get("events", 0.0)
    proc = _run_step(cmd, step_timeout, allow_active_extension=True)
    stdout_chunks.append(proc.stdout or "")
    stderr_chunks.append(proc.stderr or "")
    if (
        proc.returncode != 0
        and sleep_wake_stats.get("events", 0.0) > sleep_before
    ):
      err_cls, _ = _classify_pip_install_error(
          proc.stderr or "", proc.stdout or ""
      )
      if err_cls == "pip_network_error":
        remaining, _, _ = _pip_step_budget_s(10.0)
        if remaining >= 10.0:
          logging.info(
              "Retrying %s once after system wake network drop (reusing"
              " downloaded wheel cache).",
              phase,
          )
          proc = _run_step(cmd, remaining, allow_active_extension=True)
          stdout_chunks.append(proc.stdout or "")
          stderr_chunks.append(proc.stderr or "")
    if proc.returncode != 0 and _is_corrupt_wheel_error(
        proc.stderr or "", proc.stdout or ""
    ):
      remaining, _, _ = _pip_step_budget_s(10.0)
      if remaining >= 10.0:
        active_phase = "cache_retry"
        retry_cmd = _with_no_cache_flag(cmd)
        proc_retry = _run_step(
            retry_cmd, remaining, allow_active_extension=True
        )
        stdout_chunks.append(proc_retry.stdout or "")
        stderr_chunks.append(proc_retry.stderr or "")
        return proc_retry, True
    return proc, False

  venv_create_fallback = ""
  pip_heal_report: dict[str, Any] = {}
  try:
    if needs_venv_recreate or not existing_venv:
      active_phase = "venv_create"
      venv_dir.parent.mkdir(parents=True, exist_ok=True)
      live_state, live_err = _inspect_venv_dir_safety(venv_dir)
      if live_state == "dangling_symlink":
        venv_dir.unlink(missing_ok=True)
      elif live_state in ("live_symlink", "regular_file", "non_venv_dir"):
        return _invalid_venv_path_result(live_err, cmds=executed_cmds)
      proc_create = _run_step(create_cmd, min(120.0, timeout_s))
      stdout_chunks.append(proc_create.stdout or "")
      stderr_chunks.append(proc_create.stderr or "")
      if proc_create.returncode != 0:
        fallback_cands: list[tuple[str, list[str]]] = []
        if uv_bin and not using_uv_venv:
          fallback_cands.append((
              "uv_venv",
              [uv_bin, "venv", "--clear", "--python", py_exec, str(venv_dir)],
          ))
        if not using_uv_venv:
          fallback_cands.append((
              "without_pip",
              [
                  py_exec,
                  "-m",
                  "venv",
                  "--clear",
                  "--without-pip",
                  str(venv_dir),
              ],
          ))
        create_rc = proc_create.returncode
        for fb_name, fb_cmd in fallback_cands:
          proc_fb = _run_step(fb_cmd, min(120.0, timeout_s))
          stdout_chunks.append(proc_fb.stdout or "")
          stderr_chunks.append(proc_fb.stderr or "")
          if proc_fb.returncode == 0:
            venv_create_fallback = fb_name
            create_rc = 0
            break
          create_rc = proc_fb.returncode
        if create_rc != 0:
          err_tail = "\n".join(stderr_chunks)[-3000:].strip()
          out_tail = "\n".join(stdout_chunks)[-3000:].strip()
          err_code, detail_summary = _classify_pip_install_error(
              err_tail, out_tail
          )
          return (
              {
                  "invoked": True,
                  "mode": "permissive_python_venv",
                  "dry_run": False,
                  "timed_out": False,
                  "core_only": core_only,
                  "venv_dir": str(venv_dir),
                  "packages": list(packages),
                  "commands": executed_cmds,
                  "exit_code": create_rc,
                  "error_code": err_code,
                  "copyleft_cli_auto_installed": False,
                  "zero_sudo_mode": True,
                  "stdout": out_tail,
                  "stderr": err_tail,
              },
              (
                  "Failed to create isolated CAD Python venv at"
                  f" {venv_dir} (exit code {create_rc})"
                  + (f": {detail_summary}" if detail_summary else ".")
              ),
          )
      if (using_uv_venv or venv_create_fallback) and not use_uv_pip:
        pip_heal_report = ensure_cad_venv_has_pip(
            str(venv_dir),
            allow_heal=True,
            is_windows=win,
            run_fn=run_fn,
            urlopen_fn=urlopen_fn,
        )
        if not pip_heal_report.get("pip_present"):
          err_tail = "\n".join(stderr_chunks)[-3000:].strip()
          out_tail = "\n".join(stdout_chunks)[-3000:].strip()
          heal_err = str(pip_heal_report.get("heal_error") or "").strip()
          heal_err_code = "pip_ensurepip_failed"
          if heal_err:
            classified_heal_code, _ = _classify_pip_install_error(heal_err, "")
            if classified_heal_code not in (
                "pip_install_failed",
                "pip_ensurepip_failed",
            ):
              heal_err_code = classified_heal_code
          heal_msg = (
              "Created CAD Python venv without `ensurepip`, but failed to"
              f" bootstrap `pip` inside {venv_dir}."
          )
          if heal_err:
            heal_msg += f" ({heal_err})"
          return (
              {
                  "invoked": True,
                  "mode": "permissive_python_venv",
                  "dry_run": False,
                  "timed_out": False,
                  "core_only": core_only,
                  "venv_dir": str(venv_dir),
                  "packages": list(packages),
                  "commands": executed_cmds,
                  "exit_code": 1,
                  "error_code": heal_err_code,
                  "copyleft_cli_auto_installed": False,
                  "zero_sudo_mode": True,
                  "venv_create_fallback": venv_create_fallback,
                  "pip_heal": pip_heal_report,
                  "stdout": out_tail,
                  "stderr": err_tail,
              },
              heal_msg,
          )

    extended_only_pkgs = tuple(
        p
        for p in _PERMISSIVE_EXTENDED_PIP_PACKAGES
        if p not in _PERMISSIVE_CORE_PIP_PACKAGES
    )
    staged_core_lockfile_str = ""
    if not core_only and using_require_hashes and lockfile is not None:
      core_lockfile = resolve_cad_venv_requirements_lockfile(
          core_only=True, explicit_lockfile=requirements_lockfile
      )
      if core_lockfile is not None:
        try:
          is_distinct_core = core_lockfile.resolve() != lockfile.resolve()
        except OSError:
          is_distinct_core = str(core_lockfile) != lockfile_str
        if is_distinct_core:
          core_lock_ok, _ = validate_hash_pinned_requirements_file(
              core_lockfile
          )
          if core_lock_ok:
            staged_core_lockfile_str = str(core_lockfile)

    use_staged_install = not core_only and (
        bool(staged_core_lockfile_str)
        or (not using_require_hashes and bool(extended_only_pkgs))
    )
    if use_staged_install:
      if staged_core_lockfile_str:
        core_cmd = _build_pip_install_cmd(
            _PERMISSIVE_CORE_PIP_PACKAGES,
            _COMPILED_CORE_ONLY_BINARY_PACKAGES,
            use_lockfile=True,
            lockfile_override=staged_core_lockfile_str,
        )
      else:
        core_cmd = _build_pip_install_cmd(
            _PERMISSIVE_CORE_PIP_PACKAGES, _COMPILED_CORE_ONLY_BINARY_PACKAGES
        )
      core_budget = min(timeout_s, max(90.0, timeout_s * 0.6))
      proc_core, retried_core = _run_pip_install_with_cache_retry(
          core_cmd, core_budget, phase="core_packages"
      )
      if proc_core.returncode != 0:
        out_tail = "\n".join(stdout_chunks)[-3000:].strip()
        err_tail = "\n".join(stderr_chunks)[-3000:].strip()
        install_err_tail = (proc_core.stderr or "")[-3000:].strip()
        install_out_tail = (proc_core.stdout or "")[-3000:].strip()
        err_code, detail_summary = _classify_pip_install_error(
            install_err_tail, install_out_tail
        )
        report: dict[str, Any] = {
            "invoked": True,
            "mode": "permissive_python_venv",
            "dry_run": False,
            "timed_out": False,
            "core_only": core_only,
            "core_installed": False,
            "extended_installed": False,
            "partial": False,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": executed_cmds,
            "exit_code": proc_core.returncode,
            "error_code": err_code,
            "require_hashes": using_require_hashes,
            "lockfile_path": lockfile_str,
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
            "stdout": out_tail,
            "stderr": err_tail,
        }
        if staged_core_lockfile_str:
          report["core_lockfile_path"] = staged_core_lockfile_str
        if venv_create_fallback:
          report["venv_create_fallback"] = venv_create_fallback
        if pip_heal_report:
          report["pip_heal"] = pip_heal_report
        if retried_core:
          report["cache_bypass_retry"] = True
        _attach_sleep_wake_stats(report)
        return (
            report,
            (
                "Permissive Python CAD package install exited with code"
                f" {proc_core.returncode} ({err_code})"
                + (f": {detail_summary}. " if detail_summary else ". ")
                + "Inspect `installer.stderr` or retry with `core_only=True`."
            ),
        )

      if staged_core_lockfile_str:
        ext_cmd = _build_pip_install_cmd(
            packages,
            _COMPILED_EXTENDED_ONLY_BINARY_PACKAGES,
            use_lockfile=True,
            lockfile_override=lockfile_str,
            reinstall_flag=False,
        )
      else:
        ext_cmd = _build_pip_install_cmd(
            extended_only_pkgs,
            _COMPILED_EXTENDED_ONLY_BINARY_PACKAGES,
            reinstall_flag=False,
        )
      retried_ext = False
      ext_timed_out = False
      ext_reported_budget_s = timeout_s
      proc_ext: subprocess.CompletedProcess[str] | None = None
      active_phase = "extended_packages"
      remaining_ext, _, now_ext = _pip_step_budget_s(5.0)
      if remaining_ext < 5.0:
        ext_timed_out = True
        ext_reported_budget_s = max(timeout_s, now_ext - start_work_t)
      else:
        try:
          proc_ext, retried_ext = _run_pip_install_with_cache_retry(
              ext_cmd, remaining_ext, phase="extended_packages"
          )
        except subprocess.TimeoutExpired as ext_exc:
          ext_timed_out = True
          ext_reported_budget_s = max(
              timeout_s, _unbiased_working_clock_s() - start_work_t
          )
          if (
              isinstance(ext_exc.timeout, (int, float))
              and not isinstance(ext_exc.timeout, bool)
              and math.isfinite(float(ext_exc.timeout))
          ):
            ext_reported_budget_s = max(
                ext_reported_budget_s, float(ext_exc.timeout)
            )
          raw_ext_out = ext_exc.stdout or ""
          raw_ext_err = ext_exc.stderr or ""
          stdout_chunks.append(
              raw_ext_out.decode("utf-8", errors="replace")
              if isinstance(raw_ext_out, bytes)
              else str(raw_ext_out)
          )
          stderr_chunks.append(
              raw_ext_err.decode("utf-8", errors="replace")
              if isinstance(raw_ext_err, bytes)
              else str(raw_ext_err)
          )

      out_tail = "\n".join(stdout_chunks)[-3000:].strip()
      err_tail = "\n".join(stderr_chunks)[-3000:].strip()
      report = {
          "invoked": True,
          "mode": "permissive_python_venv",
          "dry_run": False,
          "timed_out": ext_timed_out,
          "core_only": core_only,
          "core_installed": True,
          "extended_installed": (
              not ext_timed_out
              and proc_ext is not None
              and proc_ext.returncode == 0
          ),
          "partial": False,
          "venv_dir": str(venv_dir),
          "packages": list(packages),
          "commands": executed_cmds,
          "exit_code": 0,
          "require_hashes": using_require_hashes,
          "lockfile_path": lockfile_str,
          "copyleft_cli_auto_installed": False,
          "zero_sudo_mode": True,
          "stdout": out_tail,
          "stderr": err_tail,
      }
      if staged_core_lockfile_str:
        report["core_lockfile_path"] = staged_core_lockfile_str
      if venv_create_fallback:
        report["venv_create_fallback"] = venv_create_fallback
      if pip_heal_report:
        report["pip_heal"] = pip_heal_report
      if retried_core or retried_ext:
        report["cache_bypass_retry"] = True
      _attach_sleep_wake_stats(report)

      if ext_timed_out:
        report["partial"] = True
        report["timeout_s"] = round(ext_reported_budget_s, 1)
        report["timeout_phase"] = active_phase
        report["error_code"] = "extended_packages_timeout"
        report["warning"] = (
            "Core CAD packages installed cleanly, but optional extended"
            f" packages timed out during phase `{active_phase}` within the"
            f" {ext_reported_budget_s:.0f}s budget. Core"
            " Build123d/ezdxf/trimesh CAD tools are ready to use now."
        )
        return report, ""
      if proc_ext is not None and proc_ext.returncode != 0:
        ext_err_tail = (proc_ext.stderr or "")[-3000:].strip()
        ext_out_tail = (proc_ext.stdout or "")[-3000:].strip()
        ext_err_code, ext_detail = _classify_pip_install_error(
            ext_err_tail, ext_out_tail
        )
        report["partial"] = True
        report["error_code"] = ext_err_code
        report["warning"] = (
            "Core CAD packages installed cleanly, but optional extended"
            f" packages exited with code {proc_ext.returncode}"
            f" ({ext_err_code})"
            + (f": {ext_detail}. " if ext_detail else ". ")
            + "Core Build123d/ezdxf/trimesh CAD tools are ready to use now."
        )
        return report, ""
      return report, ""

    proc_install, retried_cache = _run_pip_install_with_cache_retry(
        pip_cmd,
        timeout_s,
        phase="core_packages" if core_only else "extended_packages",
    )
    out_tail = "\n".join(stdout_chunks)[-3000:].strip()
    err_tail = "\n".join(stderr_chunks)[-3000:].strip()
    report = {
        "invoked": True,
        "mode": "permissive_python_venv",
        "dry_run": False,
        "timed_out": False,
        "core_only": core_only,
        "venv_dir": str(venv_dir),
        "packages": list(packages),
        "commands": executed_cmds,
        "exit_code": proc_install.returncode,
        "require_hashes": using_require_hashes,
        "lockfile_path": lockfile_str,
        "copyleft_cli_auto_installed": False,
        "zero_sudo_mode": True,
        "stdout": out_tail,
        "stderr": err_tail,
    }
    if venv_create_fallback:
      report["venv_create_fallback"] = venv_create_fallback
    if pip_heal_report:
      report["pip_heal"] = pip_heal_report
    if retried_cache:
      report["cache_bypass_retry"] = True
    _attach_sleep_wake_stats(report)
    if proc_install.returncode != 0:
      install_err_tail = (proc_install.stderr or "")[-3000:].strip()
      install_out_tail = (proc_install.stdout or "")[-3000:].strip()
      err_code, detail_summary = _classify_pip_install_error(
          install_err_tail, install_out_tail
      )
      report["error_code"] = err_code
      retry_hint = (
          "Inspect `installer.stderr`."
          if core_only
          else "Inspect `installer.stderr` or retry with `core_only=True`."
      )
      return (
          report,
          (
              "Permissive Python CAD package install exited with code"
              f" {proc_install.returncode} ({err_code})"
              + (f": {detail_summary}. " if detail_summary else ". ")
              + retry_hint
          ),
      )
    return report, ""
  except subprocess.TimeoutExpired as exc:
    raw_out = exc.stdout or ""
    raw_err = exc.stderr or ""
    out_str = (
        raw_out.decode("utf-8", errors="replace")
        if isinstance(raw_out, bytes)
        else str(raw_out)
    )
    err_str = (
        raw_err.decode("utf-8", errors="replace")
        if isinstance(raw_err, bytes)
        else str(raw_err)
    )
    is_stall = isinstance(exc, _PipStallTimeoutError)
    stall_s = (
        exc.idle_stall_s if isinstance(exc, _PipStallTimeoutError) else 0.0
    )
    stall_reason = (
        exc.stall_reason if isinstance(exc, _PipStallTimeoutError) else ""
    )
    stall_message = (
        exc.stall_message if isinstance(exc, _PipStallTimeoutError) else ""
    )
    reported_timeout_s = timeout_s
    if (
        isinstance(exc.timeout, (int, float))
        and not isinstance(exc.timeout, bool)
        and math.isfinite(float(exc.timeout))
    ):
      reported_timeout_s = max(reported_timeout_s, float(exc.timeout))
    eff_phase = active_phase or (
        "core_packages" if core_only else "extended_packages"
    )
    timeout_report: dict[str, Any] = {
        "invoked": True,
        "mode": "permissive_python_venv",
        "dry_run": False,
        "timed_out": True,
        "core_only": core_only,
        "timeout_s": round(reported_timeout_s, 1),
        "timeout_phase": eff_phase,
        "venv_dir": str(venv_dir),
        "packages": list(packages),
        "commands": executed_cmds,
        "exit_code": -1,
        "error_code": "pip_install_timeout",
        "copyleft_cli_auto_installed": False,
        "zero_sudo_mode": True,
        "stdout": out_str[-3000:].strip(),
        "stderr": err_str[-3000:].strip(),
    }
    _attach_sleep_wake_stats(timeout_report)
    if is_stall:
      timeout_report["fast_failed"] = True
      timeout_report["idle_stall_s"] = round(stall_s, 1)
      if stall_reason:
        timeout_report["stall_reason"] = stall_reason
      if core_only:
        stall_retry = (
            "Check network/proxy settings or set PIP_INDEX_URL, then retry."
        )
      else:
        stall_retry = (
            "Check network/proxy settings or set PIP_INDEX_URL, then retry"
            " with `core_only=True`."
        )
      if stall_reason == "repeating_output_spin" and stall_message:
        timeout_msg = f"{stall_message} (phase={eff_phase}). {stall_retry}"
      else:
        timeout_msg = (
            "Permissive Python CAD venv install stalled during phase"
            f" `{eff_phase}` with zero CPU/IO/output activity for"
            f" {stall_s:.1f}s (aborted early instead of waiting"
            f" {reported_timeout_s:.0f}s). {stall_retry}"
        )
    elif core_only:
      next_timeout_s = max(600, int(round(reported_timeout_s + 240.0)))
      timeout_msg = (
          "Permissive Python CAD venv install timed out after"
          f" {reported_timeout_s:.0f}s during phase `{eff_phase}` while"
          " installing core packages (already using `core_only=True`)."
          " Completed wheels remain in pip's cache, so retrying with"
          f" `timeout_s={next_timeout_s}` or installing `uv` will resume"
          " quickly."
      )
    else:
      timeout_msg = (
          "Permissive Python CAD venv install timed out after"
          f" {reported_timeout_s:.0f}s during phase `{eff_phase}`. Retry with"
          " `core_only=True`."
      )
    return timeout_report, timeout_msg
  except OSError as exc:
    return (
        {
            "invoked": True,
            "mode": "permissive_python_venv",
            "dry_run": False,
            "timed_out": False,
            "core_only": core_only,
            "venv_dir": str(venv_dir),
            "packages": list(packages),
            "commands": executed_cmds,
            "exit_code": -1,
            "error_code": "pip_os_error",
            "copyleft_cli_auto_installed": False,
            "zero_sudo_mode": True,
            "stdout": "",
            "stderr": str(exc),
        },
        f"Failed to invoke Python venv installer: {exc}",
    )


def discover_opensource_cad_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `tool_harness/opensource_cad_tools.py` across workspace and plugin roots.

  Args:
    explicit_path: Optional explicit filesystem path override; when empty,
      checks `GEMCAD_OS_TOOLS_PATH`, sibling `tool_harness/`, current
      `google3` root, and `~/.gemini/config/plugins/gemcad/runtime/`.

  Returns:
    Resolved `pathlib.Path` if present on disk, otherwise `None`.
  """
  explicit_cands: list[pathlib.Path] = []
  env_override = explicit_path or os.environ.get("GEMCAD_OS_TOOLS_PATH", "")
  if env_override.strip():
    explicit_cands.append(pathlib.Path(env_override.strip()).expanduser())

  ws_cands: list[pathlib.Path] = []
  here_raw = pathlib.Path(__file__).parent
  ws_cands.append(here_raw / "tool_harness" / "opensource_cad_tools.py")
  ws_cands.append(
      here_raw.parent / "tool_harness" / "opensource_cad_tools.py"
  )
  cwd_cands: list[pathlib.Path] = []
  pwd_env = os.environ.get("PWD", "")
  if pwd_env:
    cwd_cands.append(pathlib.Path(pwd_env))
  try:
    cwd_cands.append(pathlib.Path(os.getcwd()))
  except OSError:
    pass
  for cwd_cand in cwd_cands:
    try:
      if not str(cwd_cand):
        continue
      for ancestor in (cwd_cand, *cwd_cand.parents):
        if ancestor.name == "google3":
          ws_cands.append(
              ancestor
              / "prototypes"
              / "projects"
              / "physical_engineering"
              / "tool_harness"
              / "opensource_cad_tools.py"
          )
          break
    except OSError:
      pass

  here = pathlib.Path(__file__).resolve().parent
  ws_cands.append(here / "tool_harness" / "opensource_cad_tools.py")
  ws_cands.append(here.parent / "tool_harness" / "opensource_cad_tools.py")

  fallback_cands = [
      here / "opensource_cad_tools.py",
      here / "runtime" / "opensource_cad_tools.py",
      pathlib.Path.home()
      / ".gemini"
      / "config"
      / "plugins"
      / "gemcad"
      / "runtime"
      / "tool_harness"
      / "opensource_cad_tools.py",
      pathlib.Path.home()
      / ".gemini"
      / "config"
      / "plugins"
      / "gemcad"
      / "runtime"
      / "opensource_cad_tools.py",
  ]
  head_path = (
      registry.PIPER_HEAD_TOOL_HARNESS_ROOT / "opensource_cad_tools.py"
  )
  return registry.select_freshest_tool_path(
      explicit_cands, ws_cands, head_path, fallback_cands
  )


_LOADED_OS_TOOLS_CACHE: tuple[Any, str] | None = None


def load_opensource_cad_tools_module(
    explicit_path: str = "",
    *,
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads or reloads `opensource_cad_tools` for Blaze or standalone MCP mode.

  Args:
    explicit_path: Optional explicit path to `opensource_cad_tools.py`.
    force_reload: If True, reloads from disk even if already imported.

  Returns:
    Tuple `(module_object, resolved_source_path)`.
  """
  global _LOADED_OS_TOOLS_CACHE  # pylint: disable=global-statement
  if (
      not explicit_path
      and not force_reload
      and _LOADED_OS_TOOLS_CACHE is not None
  ):
    return _LOADED_OS_TOOLS_CACHE

  src_path = discover_opensource_cad_tools_path(explicit_path)
  if _static_os_tools is not None and not explicit_path and not force_reload:
    mod_file = getattr(_static_os_tools, "__file__", "") or ""
    res = (_static_os_tools, str(src_path or mod_file))
    _LOADED_OS_TOOLS_CACHE = res
    return res

  if src_path is not None and src_path.is_file():
    mod_name = "_gemcad_dynamic_opensource_cad_tools"
    spec = importlib.util.spec_from_file_location(mod_name, str(src_path))
    if spec is not None and spec.loader is not None:
      module = importlib.util.module_from_spec(spec)
      sys.modules[mod_name] = module
      spec.loader.exec_module(module)
      res = (module, str(src_path))
      if not explicit_path:
        _LOADED_OS_TOOLS_CACHE = res
      return res

  if _static_os_tools is not None:
    reloaded = (
        importlib.reload(_static_os_tools) if force_reload else _static_os_tools
    )
    res = (reloaded, getattr(reloaded, "__file__", "") or "")
    if not explicit_path:
      _LOADED_OS_TOOLS_CACHE = res
    return res

  raise FileNotFoundError(
      "Could not locate `tool_harness/opensource_cad_tools.py`."
  )


class OpenSourceCadAdapter:
  """`EngineeringAdapter` exposing zero-license open-source CAD, ECAD & CAE tools."""

  def __init__(
      self,
      *,
      os_tools_path: str = "",
      default_backend: str = "local",
      xbox_exec_prefix: Sequence[str] | None = None,
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    """Initializes the open-source CAD/ECAD/CAE adapter.

    Args:
      os_tools_path: Optional explicit path to `opensource_cad_tools.py`.
      default_backend: Default execution backend (`'local'` or `'xbox'`).
      xbox_exec_prefix: Optional command prefix used when executing inside an
        external XBox Debian/Emerald container (`backend == 'xbox'`).
      idle_release_s: Idle timeout in seconds before auto-releasing sessions.
      scratch_root_override: Optional base directory for per-conversation
        scratch workspaces; defaults to deterministic
        `/tmp/gemcad_opensource_sessions_<uid>` (or under `TEST_TMPDIR`).
    """
    self._explicit_tools_path = os_tools_path
    norm_backend = default_backend.strip().lower() or "local"
    if _is_external_mode() and norm_backend == "xbox":
      norm_backend = "local"
    self._default_backend = (
        "local" if norm_backend == "cloudtop" else norm_backend
    )
    self._xbox_exec_prefix: tuple[str, ...] = (
        ()
        if _is_external_mode()
        else (tuple(xbox_exec_prefix) if xbox_exec_prefix is not None else ())
    )
    self._idle_release_s = float(idle_release_s)
    if scratch_root_override:
      os.makedirs(scratch_root_override, exist_ok=True)
      self._scratch_root = os.path.abspath(scratch_root_override)
    else:
      self._scratch_root = resolve_persistent_sessions_root()

    self._os_mod, self._source_path = load_opensource_cad_tools_module(
        self._explicit_tools_path
    )
    self._loaded_mtime = (
        os.path.getmtime(self._source_path)
        if self._source_path and os.path.isfile(self._source_path)
        else 0.0
    )
    self._sessions: dict[str, _ManagedOpenSourceSession] = {}
    self._solidcraft_clients: dict[
        str, solidcraft_bridge.SolidCraftMcpClient
    ] = {}
    self._blender_mcp_clients: dict[
        str, blender_mcp_bridge.BlenderMcpClient
    ] = {}
    self._tool_schemas: list[dict[str, Any]] = []
    self._tool_names: set[str] = set()
    self._cached_capabilities: dict[str, Any] | None = None
    self._rebuild_tool_schemas()

  @property
  def name(self) -> str:
    """Short lowercase adapter identifier (`'opensource'`)."""
    return ADAPTER_NAME

  @property
  def display_name(self) -> str:
    """Human-readable adapter title."""
    return ADAPTER_DISPLAY_NAME

  @property
  def description(self) -> str:
    """One-line summary of the open-source CAD/ECAD/CAE/Studio adapter."""
    return (
        "Zero-license parametric B-Rep CAD (FreeCAD, CadQuery, Build123d, "
        "OpenSCAD), 3D FEA (Gmsh + CalculiX ccx), ECAD/SPICE (KiCad + "
        "Ngspice), and photorealistic Cycles studio rendering (Blender) on "
        "Linux Cloudtops, XBox containers, and Windows."
    )

  def _rebuild_tool_schemas(self) -> None:
    """Introspects `OpenSourceCadStatefulSession` tool methods into MCP schemas."""
    probe_dir = os.path.join(self._scratch_root, "_schema_probe")
    probe_session = self._os_mod.OpenSourceCadStatefulSession(
        scratch_dir=probe_dir,
        backend=self._default_backend,
    )
    try:
      spec = self._os_mod.build_opensource_cad_customization_spec(probe_session)
      schemas: list[dict[str, Any]] = []
      names: set[str] = set()
      for fn in spec.tools:
        schema = registry.function_to_mcp_schema(fn)
        schemas.append(schema)
        names.add(schema["name"])
      sc_schema = registry.function_to_mcp_schema(
          self._solidcraft_execute_schema_fn,
          name_override="solidcraft_execute",
      )
      schemas.append(sc_schema)
      names.add("solidcraft_execute")
      bl_schema = registry.function_to_mcp_schema(
          self._blender_mcp_execute_schema_fn,
          name_override="blender_mcp_execute",
      )
      schemas.append(bl_schema)
      names.add("blender_mcp_execute")
      self._tool_schemas = schemas
      self._tool_names = names
    finally:
      probe_session.close()

  def _maybe_reload_if_stale(self) -> bool:
    """Hot-reloads `opensource_cad_tools.py` if modified on disk."""
    if not self._source_path or not os.path.isfile(self._source_path):
      return False
    try:
      disk_mtime = os.path.getmtime(self._source_path)
    except OSError:
      return False
    if disk_mtime <= self._loaded_mtime:
      return False

    self._os_mod, self._source_path = load_opensource_cad_tools_module(
        self._explicit_tools_path, force_reload=True
    )
    self._loaded_mtime = disk_mtime
    self._cached_capabilities = None
    self._rebuild_tool_schemas()
    for managed in self._sessions.values():
      managed.session.__class__ = self._os_mod.OpenSourceCadStatefulSession
    return True

  def _conversation_scratch_dir(
      self, conversation_id: str, backend: str
  ) -> str:
    safe_conv = _SAFE_ID_RE.sub("_", conversation_id.strip())[:64] or "default"
    leaf = safe_conv if backend == "local" else f"{safe_conv}_{backend}"
    path = os.path.join(self._scratch_root, leaf)
    return _mkdir_owner_only(path)

  def _get_or_create_session(
      self,
      conversation_id: str,
      *,
      backend: str = "",
  ) -> _ManagedOpenSourceSession:
    existing = self._sessions.get(conversation_id)
    if existing is not None and not existing.idle_auto_released:
      if not backend or existing.backend == backend:
        return existing

    eff_backend = backend or (
        existing.backend if existing is not None else self._default_backend
    )
    if eff_backend == "cloudtop":
      eff_backend = "local"
    if _is_external_mode() and eff_backend == "xbox":
      raise ValueError(
          "Backend 'xbox' is unavailable in external mode; use 'local'."
      )
    ws_dir = self._conversation_scratch_dir(conversation_id, eff_backend)
    sess = self._os_mod.OpenSourceCadStatefulSession(
        scratch_dir=ws_dir,
        backend=eff_backend,
        xbox_exec_prefix=(
            self._xbox_exec_prefix
            if (eff_backend == "xbox" and not _is_external_mode())
            else None
        ),
    )
    managed = _ManagedOpenSourceSession(
        conversation_id=conversation_id,
        backend=eff_backend,
        session=sess,
        last_used_monotonic=_unbiased_working_clock_s(),
        idle_auto_released=False,
    )
    self._sessions[conversation_id] = managed
    return managed

  def list_tools(self) -> list[dict[str, Any]]:
    """Returns MCP tool schema dicts provided by this adapter."""
    self._maybe_reload_if_stale()
    return [json.loads(json.dumps(schema)) for schema in self._tool_schemas]

  def owns_tool(self, tool_name: str) -> bool:
    """Returns True if `tool_name` belongs to `OpenSourceCadAdapter`."""
    self._maybe_reload_if_stale()
    return tool_name in self._tool_names

  def _coerce_arguments(
      self,
      method: Callable[..., Any],
      raw_args: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Filters tool arguments and normalizes safe aliases for `method`."""
    return registry.coerce_tool_arguments(
        method, raw_args, respect_var_keyword=True
    )

  def _solidcraft_execute_schema_fn(
      self,
      action: str = "call_tool",
      mcp_tool_name: str = "",
      arguments: Mapping[str, Any] | None = None,
      commands: Sequence[Mapping[str, Any]] | None = None,
      query: str = "",
      export_path: str = "",
      export_format: str = "",
      connect_mode: str = "auto",
      live_port: int = 0,
      timeout_s: float = solidcraft_bridge.DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Proxies commands to a user-installed SolidCraft (`solidcraft-cli mcp`) session.

    Supports Bring-Your-Own (BYO) SolidCraft installations in either live
    desktop mode (bridging `127.0.0.1:27878` or uplink-forwarded Windows port
    via `--connect`) or headless stdio mode (`solidcraft-cli mcp`).
    Automatically
    tracks exported `.step`/`.stl` artifacts so `gemcad_viewer_open`,
    `gemcad_query_model_db`, CalculiX FEA, and Blender Cycles can inspect them.

    Args:
      action: One of `'status'`, `'list_tools'`, `'call_tool'`, `'batch'`,
        `'find_commands'`, `'inspect_design'`, `'measure'`, `'screenshot'`,
        `'export'`, `'restart'`, or `'close'`.
      mcp_tool_name: Target SolidCraft MCP tool name for `action='call_tool'`
        (e.g. `'call_command'`, `'set_parameter'`, `'body_topology'`).
      arguments: Optional JSON argument dictionary forwarded to SolidCraft MCP.
      commands: Optional list of `{"command": "...", "params": {...}}` steps for
        atomic `action='batch'`.
      query: Optional search query string for `action='find_commands'`.
      export_path: Optional file path for `action='export'` (relative paths
        resolve inside the conversation workspace).
      export_format: Optional format (`'step'`, `'stl'`, `'3mf'`, `'dxf'`,
        `'urdf'`) for `action='export'`.
      connect_mode: `'auto'` (default; connects live if `:27878` is open else
        headless), `'live'`, or `'headless'`.
      live_port: Optional explicit loopback TCP port override.
      timeout_s: RPC timeout in seconds (default 60).

    Returns:
      Structured result dictionary from SolidCraft MCP and exported paths.
    """
    del action
    return {
        "mcp_tool_name": mcp_tool_name,
        "arguments": arguments,
        "commands": commands,
        "query": query,
        "export_path": export_path,
        "export_format": export_format,
        "connect_mode": connect_mode,
        "live_port": live_port,
        "timeout_s": timeout_s,
    }

  def _get_or_create_solidcraft_client(
      self,
      conversation_id: str,
      workspace_dir: str,
      *,
      connect_mode: str = "auto",
      live_port: int = 0,
  ) -> solidcraft_bridge.SolidCraftMcpClient:
    """Returns a cached or freshly configured SolidCraft MCP bridge client."""
    existing = self._solidcraft_clients.get(conversation_id)
    if existing is not None and live_port == 0:
      return existing
    if existing is not None:
      existing.close()
    client = solidcraft_bridge.SolidCraftMcpClient(
        workspace_dir=workspace_dir,
        connect_mode=connect_mode or "auto",
        live_port=live_port,
    )
    self._solidcraft_clients[conversation_id] = client
    return client

  def _blender_mcp_execute_schema_fn(
      self,
      action: str = "status",
      mcp_tool_name: str = "",
      arguments: Mapping[str, Any] | None = None,
      code: str = "",
      live_host: str = "",
      live_port: int = 0,
      timeout_s: float = blender_mcp_bridge.DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Proxies commands to a user-installed official Blender Lab MCP server.

    Bring-Your-Own (BYO) only: never auto-downloads or installs `blender-mcp`
    (GPL-3.0-or-later, Blender 5.1+). Connects lazily over stdio JSON-RPC 2.0
    only when called. If a standalone Blender plugin's MCP tools are already
    active in the session, prefer calling those directly to avoid contending on
    the add-on's local port. For headless Blender 4.x/5.x editing, `.glb`
    export, and studio rendering without an add-on, use
    `blender_studio_render`.

    Args:
      action: One of `'status'`, `'list_tools'`, `'call_tool'`,
        `'execute_code'`, `'get_scene_info'`, `'restart'`, or `'close'`.
      mcp_tool_name: Target MCP tool name for `action='call_tool'`.
      arguments: Optional argument dictionary forwarded to `mcp_tool_name`.
      code: Python (`bpy`) code for `action='execute_code'`.
      live_host: Optional loopback host override (`'127.0.0.1'`, `'localhost'`,
        or `'::1'`).
      live_port: Optional loopback TCP port override (default 9876).
      timeout_s: RPC timeout in seconds (default 60).

    Returns:
      Structured result dictionary from the Blender Lab MCP server.
    """
    del action
    return {
        "mcp_tool_name": mcp_tool_name,
        "arguments": arguments,
        "code": code,
        "live_host": live_host,
        "live_port": live_port,
        "timeout_s": timeout_s,
    }

  def _get_or_create_blender_mcp_client(
      self,
      conversation_id: str,
      workspace_dir: str,
      *,
      live_host: str = "",
      live_port: int = 0,
      replace_on_mismatch: bool = True,
  ) -> blender_mcp_bridge.BlenderMcpClient:
    """Returns a cached or freshly configured Blender Lab MCP proxy client."""
    existing = self._blender_mcp_clients.get(conversation_id)
    req_host = live_host.strip()
    if existing is not None:
      if not req_host and live_port == 0:
        return existing
      host_matches = (not req_host) or (
          blender_mcp_bridge.resolve_blender_mcp_host(existing.live_host)
          == blender_mcp_bridge.resolve_blender_mcp_host(req_host)
      )
      port_matches = (live_port == 0) or (
          blender_mcp_bridge.resolve_blender_mcp_port(existing.live_port)
          == live_port
      )
      if host_matches and port_matches:
        return existing
    client = blender_mcp_bridge.BlenderMcpClient(
        workspace_dir=workspace_dir,
        live_host=req_host,
        live_port=live_port,
    )
    if not replace_on_mismatch:
      return client
    if existing is not None:
      existing.close()
    self._blender_mcp_clients[conversation_id] = client
    return client

  def _resolve_preflight_workspace_source(
      self,
      arguments: Mapping[str, Any],
      *,
      inline_text: str,
      inline_param_name: str,
      file_param_name: str,
      tool_name: str,
      conversation_id: str,
      eff_backend: str,
      allow_empty: bool = False,
  ) -> tuple[str, bool, dict[str, Any] | None]:
    """Resolves inline vs workspace file input for adapter preflight.

    Delegates to `opensource_cad_tools._resolve_workspace_file_input` so
    preflight and `check_only=True` share identical path resolution, conflict
    rejection (inline + file path), and structured error codes.

    Args:
      arguments: Raw MCP tool arguments mapping.
      inline_text: Inline source string passed by the caller.
      inline_param_name: Name of the inline source parameter (for errors).
      file_param_name: Name of the workspace file path parameter.
      tool_name: Name of the MCP tool being invoked.
      conversation_id: Active conversation ID for session lookup.
      eff_backend: Effective backend name for error payloads.
      allow_empty: Whether empty source is permitted.

    Returns:
      Tuple `(source_text, file_was_specified, error_payload)`.
    """
    raw_path = str(arguments.get(file_param_name) or "").strip()
    raw_wd = str(arguments.get("working_dir") or "").strip()
    if not raw_path and not raw_wd:
      return inline_text, False, None

    resolver = getattr(self._os_mod, "_resolve_workspace_file_input", None)
    if not callable(resolver):
      return inline_text, bool(raw_path), None

    existing = self._sessions.get(conversation_id)
    scratch_dir = (
        str(getattr(existing.session, "scratch_dir", "") or "")
        if existing is not None
        else self._scratch_root
    )
    resolved_in, resolve_err = resolver(
        inline_text=inline_text,
        file_path=raw_path,
        working_dir=raw_wd,
        scratch_dir=scratch_dir,
        tool_name=tool_name,
        inline_param_name=inline_param_name,
        file_param_name=file_param_name,
        allow_empty=allow_empty,
        create_missing_working_dir=False,
    )
    if resolve_err is not None:
      err_out = dict(resolve_err)
      err_out.setdefault("gemcad_adapter", self.name)
      err_out.setdefault("gemcad_backend", eff_backend)
      return "", bool(raw_path), err_out
    assert resolved_in is not None
    return resolved_in.text, bool(resolved_in.source_path), None

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Executes `tool_name` for `conversation_id` and returns a JSON dict."""
    self._maybe_reload_if_stale()
    if tool_name not in self._tool_names:
      return {
          "status": "error",
          "error": (
              f"Tool {tool_name!r} is not provided by OpenSourceCadAdapter."
          ),
      }

    if tool_name == "cadquery_or_build123d_execute":
      poll_or_cancel_cq = bool(
          str(arguments.get("job_id") or "").strip()
          or str(arguments.get("cancel_job_id") or "").strip()
      )
      if poll_or_cancel_cq:
        arguments = dict(arguments)
        arguments.setdefault("python_code", "")
      else:
        raw_inline_code = registry.extract_code_argument(arguments)
        req_engine = str(arguments.get("engine") or "auto").strip().lower()
        check_only = bool(arguments.get("check_only", False))
        existing_sess = self._sessions.get(conversation_id)
        eff_backend = (
            existing_sess.backend
            if existing_sess is not None
            else self._default_backend
        )
        code_src, has_script_path, ws_err = (
            self._resolve_preflight_workspace_source(
                arguments,
                inline_text=raw_inline_code,
                inline_param_name="python_code",
                file_param_name="script_path",
                tool_name=tool_name,
                conversation_id=conversation_id,
                eff_backend=eff_backend,
                allow_empty=bool(
                    str(arguments.get("inspect_context_path") or "").strip()
                ),
            )
        )
        if ws_err is not None:
          return ws_err
        if not bool(arguments.get("skip_preflight_lint", False)):
          known_os_globals = (
              script_preflight.CADQUERY_PRELUDE_GLOBALS
              if req_engine == "cadquery"
              else script_preflight.BUILD123D_PRELUDE_GLOBALS
          )
          if has_script_path:
            known_os_globals = frozenset(known_os_globals) | {"__file__"}
          skip_exp = bool(arguments.get("skip_export", False))
          out_step_p = str(arguments.get("output_step_path") or "").strip()
          exp_step_name = str(
              arguments.get("export_step_name", "cq_model.step") or ""
          ).strip()
          exp_stl_arg = arguments.get("export_stl")
          ren_views_arg = arguments.get("render_views")
          eff_ren = (
              bool(ren_views_arg)
              if ren_views_arg is not None
              else (exp_stl_arg is None or bool(exp_stl_arg))
          )
          allow_no_res = skip_exp or (
              not out_step_p
              and not exp_step_name
              and exp_stl_arg is not None
              and not exp_stl_arg
              and not eff_ren
          )
          explicit_step = bool(out_step_p) or (
              bool(exp_step_name) and exp_step_name != "cq_model.step"
          )
          has_inspect_ctx = bool(
              str(arguments.get("inspect_context_path") or "").strip()
          )
          req_result = not skip_exp and not allow_no_res and not has_inspect_ctx
          shared_issues = script_preflight.check_python_script_preflight(
              code_src,
              filename=f"<{tool_name}>",
              known_globals=known_os_globals,
              check_undefined_names=True,
              check_unimported_stdlib=True,
              preimported_stdlib=(),
              check_unbound_local=True,
              check_py311_fstring_backslash=False,
              check_top_level_use_before_def=True,
              require_result_assignment=req_result,
              explicit_step_requested=explicit_step,
          )
          if shared_issues:
            pre_fail = script_preflight.format_preflight_failure(
                shared_issues,
                tool_name=tool_name,
                target_label=req_engine or "auto",
            )
            pre_fail["engine"] = req_engine or "auto"
            pre_fail["gemcad_adapter"] = self.name
            pre_fail["gemcad_backend"] = eff_backend
            return pre_fail
        if check_only:
          ok_chk = script_preflight.format_preflight_ok(
              tool_name=tool_name, target_label=req_engine or "auto"
          )
          ok_chk["engine"] = req_engine or "auto"
          ok_chk["gemcad_adapter"] = self.name
          ok_chk["gemcad_backend"] = eff_backend
          return ok_chk

    if tool_name in (
        "freecad_execute_python",
        "blender_studio_render",
        "ngspice_run_simulation",
        "openscad_build_and_render",
        "calculix_gmsh_run_fea",
    ):
      check_only = bool(arguments.get("check_only", False))
      skip_pre = bool(arguments.get("skip_preflight_lint", False))
      existing_sess = self._sessions.get(conversation_id)
      eff_backend = (
          existing_sess.backend
          if existing_sess is not None
          else self._default_backend
      )
      os_issues: list[dict[str, Any]] = []
      target_lbl = tool_name
      if tool_name == "freecad_execute_python":
        target_lbl = "FreeCAD"
        poll_or_cancel_fc = bool(
            str(arguments.get("job_id") or "").strip()
            or str(arguments.get("cancel_job_id") or "").strip()
        )
        if poll_or_cancel_fc:
          arguments = dict(arguments)
          arguments.setdefault("python_code", "")
          check_only = False
        else:
          raw_fc_code = registry.extract_code_argument(arguments)
          code_src, _, ws_err = self._resolve_preflight_workspace_source(
              arguments,
              inline_text=raw_fc_code,
              inline_param_name="python_code",
              file_param_name="script_path",
              tool_name=tool_name,
              conversation_id=conversation_id,
              eff_backend=eff_backend,
          )
          if ws_err is not None:
            return ws_err
          if not skip_pre and code_src.strip():
            os_issues = script_preflight.check_python_script_preflight(
                code_src,
                filename="<freecad_exec>",
                check_unimported_stdlib=True,
                preimported_stdlib=("json", "os", "sys"),
                check_unbound_local=True,
            )
      elif tool_name == "blender_studio_render":
        target_lbl = "Blender"
        raw_bl_code = str(
            arguments.get("python_code")
            or arguments.get("code")
            or arguments.get("blender_python_code")
            or arguments.get("custom_script")
            or ""
        )
        code_src, _, ws_err = self._resolve_preflight_workspace_source(
            arguments,
            inline_text=raw_bl_code,
            inline_param_name="python_code",
            file_param_name="script_path",
            tool_name=tool_name,
            conversation_id=conversation_id,
            eff_backend=eff_backend,
            allow_empty=True,
        )
        if ws_err is not None:
          return ws_err
        if not skip_pre:
          if code_src.strip():
            os_issues.extend(
                script_preflight.check_python_script_preflight(
                    code_src,
                    filename="<blender_render>",
                    check_unimported_stdlib=True,
                    preimported_stdlib=(
                        "ast",
                        "hashlib",
                        "json",
                        "math",
                        "os",
                        "shutil",
                        "subprocess",
                        "sys",
                        "time",
                        "warnings",
                    ),
                    check_unbound_local=True,
                )
            )
          for j_field in ("input_files_json", "views_json"):
            raw_j = arguments.get(j_field)
            if isinstance(raw_j, str) and raw_j.strip().startswith(("[", "{")):
              try:
                json.loads(raw_j)
              except ValueError as exc:
                os_issues.append({
                    "line": 1,
                    "code": "invalid_json_arg",
                    "message": f"Invalid JSON in `{j_field}`: {exc}",
                    "fix": f"Pass valid JSON syntax for `{j_field}`.",
                })
      elif tool_name == "ngspice_run_simulation":
        target_lbl = "Ngspice"
        raw_netlist = str(
            arguments.get("netlist_cir")
            or arguments.get("spice_netlist")
            or arguments.get("netlist")
            or ""
        )
        netlist_src, _, ws_err = self._resolve_preflight_workspace_source(
            arguments,
            inline_text=raw_netlist,
            inline_param_name="netlist_cir",
            file_param_name="netlist_path",
            tool_name=tool_name,
            conversation_id=conversation_id,
            eff_backend=eff_backend,
        )
        if ws_err is not None:
          return ws_err
        if not skip_pre and (netlist_src.strip() or check_only):
          os_issues = script_preflight.check_spice_netlist_preflight(
              netlist_src
          )
      elif tool_name == "openscad_build_and_render":
        target_lbl = "OpenSCAD"
        raw_scad = str(arguments.get("scad_code") or "")
        scad_src, _, ws_err = self._resolve_preflight_workspace_source(
            arguments,
            inline_text=raw_scad,
            inline_param_name="scad_code",
            file_param_name="scad_path",
            tool_name=tool_name,
            conversation_id=conversation_id,
            eff_backend=eff_backend,
        )
        if ws_err is not None:
          return ws_err
        if not skip_pre and scad_src.strip():
          os_issues = script_preflight.check_openscad_preflight(scad_src)
      elif tool_name == "calculix_gmsh_run_fea":
        target_lbl = "CalculiX/Gmsh"
        poll_or_cancel_ccx = bool(
            str(arguments.get("job_id") or "").strip()
            or str(arguments.get("cancel_job_id") or "").strip()
        )
        if poll_or_cancel_ccx:
          check_only = False
        elif not skip_pre:
          st_raw = str(arguments.get("study_type") or "").strip().lower()
          valid_studies = {
              "",
              "custom",
              "static",
              "frequency",
              "modal",
              "buckle",
              "buckling",
              "thermal",
              "heat_transfer",
          }
          if st_raw not in valid_studies:
            os_issues.append({
                "line": 1,
                "code": "invalid_study_type",
                "message": (
                    f"Unsupported `study_type` {st_raw!r}; expected one of"
                    " static, frequency/modal, buckle/buckling,"
                    " thermal/heat_transfer, or custom."
                ),
                "fix": "Set `study_type` to a supported CalculiX analysis.",
            })
          for num_key, lo, hi, desc in (
              ("mesh_size_mm", 0.0, None, "must be > 0"),
              ("youngs_modulus_mpa", 0.0, None, "must be > 0"),
              ("poissons_ratio", 0.0, 0.5, "must be in (0, 0.5)"),
          ):
            raw_num = arguments.get(num_key)
            if raw_num is not None and not isinstance(raw_num, bool):
              try:
                f_val = float(raw_num)
                if f_val <= lo or (hi is not None and f_val >= hi):
                  os_issues.append({
                      "line": 1,
                      "code": f"invalid_{num_key}",
                      "message": f"`{num_key}={f_val}` is invalid ({desc}).",
                      "fix": f"Set `{num_key}` to a physically valid value.",
                  })
              except (TypeError, ValueError):
                os_issues.append({
                    "line": 1,
                    "code": f"invalid_{num_key}",
                    "message": f"`{num_key}` must be numeric.",
                    "fix": f"Pass a numeric value for `{num_key}`.",
                })
          raw_step = str(arguments.get("step_file_path") or "").strip()
          raw_custom_path = str(arguments.get("custom_inp_path") or "").strip()
          raw_custom_content = str(arguments.get("custom_inp_content") or "")
          eff_inp_path = raw_custom_path or (
              raw_step if raw_step.lower().endswith(".inp") else ""
          )
          if st_raw == "custom" and not (
              eff_inp_path or raw_custom_content.strip()
          ):
            os_issues.append({
                "line": 1,
                "code": "custom_study_requires_inp",
                "message": (
                    "`study_type='custom'` requires `custom_inp_path`,"
                    " `custom_inp_content`, or a `.inp` `step_file_path`."
                ),
                "fix": (
                    "Provide a CalculiX `.inp` input source or use a STEP"
                    " `study_type` ('static', 'modal', 'buckling', 'thermal')."
                ),
            })
          if eff_inp_path and raw_custom_content.strip():
            os_issues.append({
                "line": 1,
                "code": "conflicting_inp_sources",
                "message": (
                    "Provide either `custom_inp_path` (or a `.inp`"
                    " `step_file_path`) or `custom_inp_content`, not both."
                ),
                "fix": "Pass only one CalculiX `.inp` input source.",
            })
          elif raw_custom_content.strip():
            if len(raw_custom_content.encode("utf-8", errors="ignore")) <= (
                8 * 1024 * 1024
            ):
              os_issues.extend(
                  script_preflight.check_inp_deck_preflight(
                      raw_custom_content, solver_label="CalculiX"
                  )
              )
          elif eff_inp_path:
            if not eff_inp_path.lower().endswith(".inp"):
              os_issues.append({
                  "line": 1,
                  "code": "invalid_custom_inp_extension",
                  "message": (
                      "CalculiX `custom_inp_path` must end with `.inp` (got"
                      f" {eff_inp_path!r})."
                  ),
                  "fix": "Rename or save the deck with a `.inp` suffix.",
              })
            else:
              exp_inp = os.path.expanduser(eff_inp_path)
              if (
                  os.path.isfile(exp_inp)
                  and os.path.getsize(exp_inp) <= 8 * 1024 * 1024
              ):
                try:
                  inp_txt = pathlib.Path(exp_inp).read_text(
                      encoding="utf-8", errors="replace"
                  )
                except OSError:
                  inp_txt = ""
                if inp_txt:
                  os_issues.extend(
                      script_preflight.check_inp_deck_preflight(
                          inp_txt, solver_label="CalculiX"
                      )
                  )
      if os_issues:
        pre_fail = script_preflight.format_preflight_failure(
            os_issues,
            tool_name=tool_name,
            target_label=target_lbl,
        )
        pre_fail["gemcad_adapter"] = self.name
        pre_fail["gemcad_backend"] = eff_backend
        return pre_fail
      if check_only:
        ok_chk = script_preflight.format_preflight_ok(
            tool_name=tool_name, target_label=target_lbl
        )
        ok_chk["gemcad_adapter"] = self.name
        ok_chk["gemcad_backend"] = eff_backend
        return ok_chk

    managed = None
    if tool_name in (
        "cadquery_or_build123d_execute",
        "freecad_execute_python",
        "calculix_gmsh_run_fea",
    ):
      lookup_jid = (
          str(arguments.get("job_id") or "").strip()
          or str(arguments.get("cancel_job_id") or "").strip()
      )
      if lookup_jid:
        for cand in list(self._sessions.values()):
          cand_jobs = getattr(cand.session, "_cq_async_jobs", None)
          if isinstance(cand_jobs, Mapping) and lookup_jid in cand_jobs:
            managed = cand
            break
    if managed is None:
      managed = self._get_or_create_session(conversation_id)
    managed.last_used_monotonic = _unbiased_working_clock_s()
    managed.idle_auto_released = False
    if tool_name == "solidcraft_execute":
      if "cli_path" in arguments and arguments.get("cli_path") is not None:
        return {
            "status": "error",
            "ok": False,
            "tool": "solidcraft_execute",
            "gemcad_adapter": self.name,
            "gemcad_backend": managed.backend,
            "error_code": "invalid_tool_arguments",
            "error": (
                "Caller-supplied `cli_path` is not accepted in"
                " `solidcraft_execute`. Configure `GEMCAD_SOLIDCRAFT_CLI` in"
                " your environment or MCP server config to specify a custom"
                " `solidcraft-cli` binary path."
            ),
        }
      ws_dir = str(
          getattr(managed.session, "local_workspace_dir", "")
          or self._conversation_scratch_dir(conversation_id, managed.backend)
      )
      client = self._get_or_create_solidcraft_client(
          conversation_id,
          ws_dir,
          connect_mode=str(arguments.get("connect_mode") or "auto"),
          live_port=int(arguments.get("live_port") or 0),
      )
      raw_args = arguments.get("arguments")
      sc_args = raw_args if isinstance(raw_args, Mapping) else None
      raw_cmds = arguments.get("commands")
      if isinstance(raw_cmds, Sequence) and not isinstance(
          raw_cmds, (str, bytes)
      ):
        sc_cmds = raw_cmds
      else:
        sc_cmds = None
      with managed.track_in_flight():
        result = client.execute(
            action=str(arguments.get("action") or "call_tool"),
            mcp_tool_name=str(arguments.get("mcp_tool_name") or ""),
            arguments=sc_args,
            commands=sc_cmds,
            query=str(arguments.get("query") or ""),
            export_path=str(arguments.get("export_path") or ""),
            export_format=str(arguments.get("export_format") or ""),
            connect_mode=str(arguments.get("connect_mode") or ""),
            timeout_s=float(
                arguments.get("timeout_s")
                or solidcraft_bridge.DEFAULT_TIMEOUT_S
            ),
        )
      if isinstance(result, dict):
        result.setdefault("gemcad_adapter", self.name)
        result.setdefault("gemcad_backend", managed.backend)
        if result.get("active_step_path"):
          managed.session.active_step_path = str(result["active_step_path"])
        if result.get("active_stl_path"):
          managed.session.active_stl_path = str(result["active_stl_path"])
      return result

    if tool_name == "blender_mcp_execute":
      if "cli_path" in arguments and arguments.get("cli_path") is not None:
        return {
            "status": "error",
            "ok": False,
            "tool": "blender_mcp_execute",
            "gemcad_adapter": self.name,
            "gemcad_backend": managed.backend,
            "error_code": "invalid_tool_arguments",
            "error": (
                "Caller-supplied `cli_path` is not accepted in"
                " `blender_mcp_execute`. Configure `GEMCAD_BLENDER_MCP_BIN` in"
                " your environment or MCP server config to specify a custom"
                " `blender-mcp` binary path."
            ),
        }
      raw_live_port = arguments.get("live_port")
      try:
        req_live_port = (
            int(raw_live_port) if raw_live_port not in (None, "") else 0
        )
      except (TypeError, ValueError):
        req_live_port = -1
      if isinstance(raw_live_port, bool) or not 0 <= req_live_port <= 65535:
        return {
            "status": "error",
            "ok": False,
            "tool": "blender_mcp_execute",
            "gemcad_adapter": self.name,
            "gemcad_backend": managed.backend,
            "error_code": "invalid_tool_arguments",
            "error": (
                f"Invalid `live_port` {raw_live_port!r}; expected an integer"
                " in 0..65535 (0 uses the default port)."
            ),
        }
      bl_action = str(arguments.get("action") or "status")
      ws_dir = str(
          getattr(managed.session, "local_workspace_dir", "")
          or self._conversation_scratch_dir(conversation_id, managed.backend)
      )
      client = self._get_or_create_blender_mcp_client(
          conversation_id,
          ws_dir,
          live_host=str(arguments.get("live_host") or ""),
          live_port=req_live_port,
          replace_on_mismatch=bl_action.strip().lower() != "status",
      )
      raw_args = arguments.get("arguments")
      bl_args = raw_args if isinstance(raw_args, Mapping) else None
      with managed.track_in_flight():
        result = client.execute(
            action=bl_action,
            mcp_tool_name=str(arguments.get("mcp_tool_name") or ""),
            arguments=bl_args,
            code=str(arguments.get("code") or ""),
            timeout_s=float(
                arguments.get("timeout_s")
                or blender_mcp_bridge.DEFAULT_TIMEOUT_S
            ),
        )
      if isinstance(result, dict):
        result.setdefault("gemcad_adapter", self.name)
        result.setdefault("gemcad_backend", managed.backend)
      return result

    method = getattr(managed.session, tool_name)
    kwargs = self._coerce_arguments(method, arguments)
    with managed.track_in_flight():
      result = method(**kwargs)
    if isinstance(result, dict):
      result.setdefault("gemcad_adapter", self.name)
      result.setdefault("gemcad_backend", managed.backend)
      if tool_name == "os_cad_capabilities_audit":
        result["solidcraft"] = (
            solidcraft_bridge.discover_solidcraft_installation(
                probe_live_port=True
            )
        )
        result["blender_mcp"] = (
            blender_mcp_bridge.discover_blender_mcp_installation(
                probe_live_port=True
            )
        )
        self._cached_capabilities = dict(result)
    return result

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Audits open-source CAD/ECAD/CAE capabilities and optionally runs installer.

    Args:
      conversation_id: Active Antigravity conversation or session identifier.
      params: Setup options supporting `default_backend` (`'local'` in external
        mode; `'local'` or `'xbox'` internally), `install_missing_packages`
        (`bool`), `skip_apt` (`bool`), `core_only` (`bool`; defaults to `True`
        when `install_missing_packages=True` for fast `<45s`
        Build123d/DXF/Trimesh provisioning; pass `core_only=False` for full
        extras), and `dry_run` (`bool`).

    Returns:
      Structured setup report including capability audit and installer output.
    """
    if (
        "xbox_exec_prefix" in params
        and params.get("xbox_exec_prefix") is not None
    ):
      return {
          "status": "error",
          "ok": False,
          "adapter": self.name,
          "error_code": "invalid_tool_arguments",
          "error": (
              "Caller-supplied `xbox_exec_prefix` is not accepted in"
              " `gemcad_setup`."
          ),
      }
    if "venv_dir" in params and params.get("venv_dir") is not None:
      return {
          "status": "error",
          "ok": False,
          "adapter": self.name,
          "error_code": "invalid_venv_path",
          "error": (
              "Caller-supplied `venv_dir` is not accepted in `gemcad_setup`."
              " Configure `GEMCAD_OPENSOURCE_PYTHON` or `GEMCAD_OS_VENV` in"
              " your environment or MCP server config to use a custom Python"
              " virtual environment or Conda environment."
          ),
      }

    req_backend = str(params.get("default_backend") or "").strip().lower()
    if req_backend:
      if _is_external_mode():
        if (
            ext_err := registry.validate_external_backend(
                req_backend, arg_name="default_backend", adapter=self.name
            )
        ) is not None:
          return ext_err
        self._default_backend = "local"
      elif req_backend in _VALID_BACKENDS:
        self._default_backend = (
            "local" if req_backend == "cloudtop" else req_backend
        )

    managed = self._get_or_create_session(
        conversation_id, backend=self._default_backend
    )
    track_fn = getattr(managed, "track_in_flight", None)
    with track_fn() if callable(track_fn) else contextlib.nullcontext():
      return self._setup_with_session(managed, params)

  def _setup_with_session(
      self,
      managed: _ManagedOpenSourceSession,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Runs capability audit and optional provisioning with `managed` in-flight."""
    install_script = self._os_mod.resolve_install_script_path()
    run_install = bool(params.get("install_missing_packages", False))
    dry_run = bool(params.get("dry_run", False))

    installer_report: dict[str, Any] = {"invoked": False}
    setup_error: str = ""
    raw_skip_apt = params.get("skip_apt")
    skip_apt_explicit = "skip_apt" in params and raw_skip_apt is not None
    skip_apt = bool(raw_skip_apt) if skip_apt_explicit else False
    apt_skipped_no_sudo = False
    if (
        run_install
        and not dry_run
        and not skip_apt_explicit
        and os.name != "nt"
        and self._default_backend == "local"
        and not _has_passwordless_sudo()
    ):
      skip_apt = True
      apt_skipped_no_sudo = True
    skip_pip = bool(params.get("skip_pip", False))
    raw_core_only = params.get("core_only")
    core_only_explicit = "core_only" in params and raw_core_only is not None
    if core_only_explicit:
      core_only = bool(raw_core_only)
    else:
      # Keep `dry_run=True` previews aligned with real installs and surface
      # `core_only_defaulted` + `core_only_note` explicitly so callers are
      # never silently surprised that optional extras are skipped.
      core_only = bool(run_install or dry_run)
    core_only_defaulted = bool(not core_only_explicit and core_only)
    core_only_note = ""
    if core_only and (run_install or dry_run):
      skip_verb = "would be skipped" if dry_run else "are skipped"
      if core_only_defaulted:
        core_only_note = (
            "Defaulted `core_only=True` for fast (<45s) core Build123d +"
            " ezdxf + trimesh provisioning; optional extras (`cadquery`,"
            f" `manifold3d`, `coacd`, `pyvista`, `gmsh`, `mujoco`) {skip_verb}."
            " Pass `core_only=False` to install the full extras stack."
        )
      else:
        core_only_note = (
            "`core_only=True` provisions only the core Build123d + ezdxf +"
            " trimesh stack; pass `core_only=False` for optional extras"
            " (`cadquery`, `manifold3d`, `coacd`, `pyvista`, `gmsh`, `mujoco`)."
        )
    try:
      resolved_venv_path = resolve_default_cad_venv_dir("")
    except ValueError as exc:
      return {
          "status": "error",
          "adapter": self.name,
          "error_code": "invalid_venv_path",
          "error": str(exc),
      }
    if (
        (run_install or dry_run)
        and not skip_pip
        and self._default_backend == "local"
    ):
      abi_reason, abi_detail = _detect_unsupported_cad_platform_abi()
      if abi_reason:
        abi_err = (
            f"Unsupported platform ABI ({abi_detail};"
            " unsupported_platform_abi). Prebuilt `cadquery-ocp` /"
            " `build123d` wheels require 64-bit Windows, macOS, or Linux."
            " Switch to a 64-bit desktop host or use Onshape (`onshape_*`)"
            " for cloud CAD."
        )
        return {
            "status": "error",
            "adapter": self.name,
            "display_name": self.display_name,
            "zero_license_required": True,
            "backend": managed.backend,
            "error_code": "unsupported_platform_abi",
            "failure_stage": "platform_abi_check",
            "platform_abi": abi_reason,
            "installer": {
                "invoked": True,
                "mode": "permissive_python_venv",
                "dry_run": dry_run,
                "timed_out": False,
                "fast_failed": True,
                "core_only": core_only,
                "venv_dir": str(resolved_venv_path),
                "commands": [],
                "exit_code": 1,
                "error_code": "unsupported_platform_abi",
                "platform_abi": abi_reason,
                "copyleft_cli_auto_installed": False,
                "zero_sudo_mode": True,
            },
            "error": abi_err,
        }
    check_venv_pip = (
        run_install
        and not dry_run
        and not skip_pip
        and self._default_backend == "local"
    )
    will_run_shell_installer = bool(
        (run_install or dry_run)
        and os.name != "nt"
        and install_script.is_file()
    )
    will_run_python_venv_installer = bool(
        (run_install or dry_run)
        and not will_run_shell_installer
        and not skip_pip
        and self._default_backend == "local"
    )
    will_run_installer = (
        will_run_shell_installer or will_run_python_venv_installer
    )
    venv_pip_health: dict[str, Any] = {}
    if check_venv_pip:
      pre_state, _ = _inspect_venv_dir_safety(resolved_venv_path)
      pre_py = _venv_python_path(resolved_venv_path)
      pre_ver = (
          _probe_python_minor_version(str(pre_py))
          if pre_state == "clearable_venv_dir" and _is_executable_file(pre_py)
          else None
      )
      if (
          pre_ver is not None
          and _CAD_WHEEL_MIN_PYTHON <= pre_ver <= _CAD_WHEEL_MAX_PYTHON
      ):
        venv_pip_health = ensure_cad_venv_has_pip(
            venv_dir=str(resolved_venv_path),
            allow_heal=True,
        )
    if will_run_python_venv_installer:
      raw_to = params.get("timeout_s")
      setup_timeout_py: float = DEFAULT_PY_VENV_SETUP_TIMEOUT_S
      if raw_to is not None and not isinstance(raw_to, bool):
        try:
          parsed_to = float(raw_to)
          if parsed_to > 0:
            setup_timeout_py = max(5.0, parsed_to)
        except (TypeError, ValueError):
          pass
      installer_report, setup_error = provision_permissive_python_cad_venv(
          resolved_venv_path,
          core_only=core_only,
          dry_run=dry_run,
          force=bool(
              params.get("force", False) or params.get("force_reinstall", False)
          ),
          timeout_s=setup_timeout_py,
      )
      self._cached_capabilities = None
    if will_run_shell_installer:
      cmd: list[str] = ["bash", str(install_script)]
      if os.environ.get("GEMCAD_OS_VENV", "").strip():
        cmd.append(f"--venv-dir={resolved_venv_path}")
      if skip_apt:
        cmd.append("--skip-apt")
      if skip_pip:
        cmd.append("--skip-pip")
      if core_only:
        cmd.append("--core-only")
      if bool(
          params.get("force", False) or params.get("force_reinstall", False)
      ):
        cmd.append("--force")
      if dry_run:
        cmd.append("--dry-run")

      full_cmd = (
          [*self._xbox_exec_prefix, *cmd]
          if (self._default_backend == "xbox" and self._xbox_exec_prefix)
          else cmd
      )
      raw_to = params.get("timeout_s")
      setup_timeout: float | None = DEFAULT_SETUP_TIMEOUT_S
      if raw_to is not None and not isinstance(raw_to, bool):
        try:
          parsed_to = float(raw_to)
          if parsed_to > 0:
            setup_timeout = max(5.0, parsed_to)
        except (TypeError, ValueError):
          pass
      installer_env = dict(os.environ)
      installer_env["GEMCAD_NONINTERACTIVE"] = "1"
      try:
        proc = subprocess.run(
            full_cmd,
            stdin=subprocess.DEVNULL,
            env=installer_env,
            capture_output=True,
            text=True,
            timeout=setup_timeout,
            check=False,
        )
        out_tail = (proc.stdout or "")[-3000:].strip()
        err_tail = (proc.stderr or "")[-3000:].strip()
        combined_lower = f"{err_tail}\n{out_tail}".lower()
        if (
            "automatically skipping apt cli binaries" in combined_lower
            or "passwordless sudo unavailable" in combined_lower
            or "passwordless sudo is unavailable" in combined_lower
            or "skipping apt cli solvers" in combined_lower
        ):
          apt_skipped_no_sudo = True
        zero_sudo_mode = bool(skip_apt or apt_skipped_no_sudo)
        installer_report = {
            "invoked": True,
            "dry_run": dry_run,
            "timed_out": False,
            "core_only": core_only,
            "command": full_cmd,
            "exit_code": proc.returncode,
            "apt_skipped_no_sudo": apt_skipped_no_sudo,
            "apt_skipped_no_passwordless_sudo": apt_skipped_no_sudo,
            "zero_sudo_mode": zero_sudo_mode,
            "stdout": out_tail,
            "stderr": err_tail,
        }
        if not dry_run and proc.returncode != 0:
          combined_diag = "\n".join(
              part for part in (err_tail, out_tail) if part
          )
          detail_lines = [
              ln.strip() for ln in combined_diag.splitlines() if ln.strip()
          ]
          priority_lines = [
              ln
              for ln in detail_lines
              if any(tok in ln.lower() for tok in _INSTALLER_ERROR_TOKENS)
          ]
          if priority_lines:
            summary_lines: list[str] = []
            for ln in priority_lines[-5:]:
              if ln not in summary_lines:
                summary_lines.append(ln)
            detail_summary = " | ".join(summary_lines)
          else:
            detail_summary = " | ".join(detail_lines[-3:])
          if not skip_apt:
            remediation = (
                " Retry with `gemcad_setup(adapter='opensource',"
                " install_missing_packages=True, skip_apt=True,"
                " core_only=True)` to provision the zero-sudo Build123d +"
                " ezdxf venv without apt."
            )
          elif not core_only:
            remediation = (
                " Retry with `core_only=True` or inspect `installer.stderr`."
            )
          else:
            remediation = (
                " Inspect installer.stderr; if python3-venv/ensurepip is"
                " missing, install uv or run 'sudo apt-get install -y"
                " python3-venv'."
            )
          setup_error = (
              f"Open-source installer exited with code {proc.returncode}"
              + (f": {detail_summary}" if detail_summary else ".")
              + remediation
          )
      except subprocess.TimeoutExpired as exc:
        raw_out = exc.stdout or ""
        raw_err = exc.stderr or ""
        out_str = (
            raw_out.decode("utf-8", errors="replace")
            if isinstance(raw_out, bytes)
            else str(raw_out)
        )
        err_str = (
            raw_err.decode("utf-8", errors="replace")
            if isinstance(raw_err, bytes)
            else str(raw_err)
        )
        out_tail = out_str[-3000:].strip()
        err_tail = err_str[-3000:].strip()
        installer_report = {
            "invoked": True,
            "dry_run": dry_run,
            "timed_out": True,
            "core_only": core_only,
            "timeout_s": setup_timeout,
            "command": full_cmd,
            "exit_code": -1,
            "apt_skipped_no_sudo": apt_skipped_no_sudo,
            "apt_skipped_no_passwordless_sudo": apt_skipped_no_sudo,
            "zero_sudo_mode": bool(skip_apt or apt_skipped_no_sudo),
            "stdout": out_tail,
            "stderr": err_tail,
        }
        setup_error = (
            f"Open-source installer timed out after {setup_timeout:.0f}s."
            " Partial packages may already be installed (see"
            " `capabilities_audit`); retry with"
            " `gemcad_setup(adapter='opensource',"
            " install_missing_packages=True, skip_apt=True, core_only=True)`"
            " for a fast core Build123d + ezdxf install."
        )
      self._cached_capabilities = None

    if check_venv_pip and run_install and will_run_installer:
      post_state, _ = _inspect_venv_dir_safety(resolved_venv_path)
      if not (
          setup_error
          and post_state in (
              "live_symlink",
              "dangling_symlink",
              "regular_file",
              "non_venv_dir",
          )
      ):
        venv_pip_health = ensure_cad_venv_has_pip(
            venv_dir=str(resolved_venv_path),
            allow_heal=(
                not bool(setup_error) and post_state == "clearable_venv_dir"
            ),
        )

    raw_fast = params.get("fast_check")
    fast_check_explicit = "fast_check" in params and raw_fast is not None
    fast_check = bool(raw_fast) if fast_check_explicit else False
    if run_install or setup_error:
      post_fast = bool(
          fast_check
          or setup_error
          or (not fast_check_explicit and (skip_apt or apt_skipped_no_sudo))
      )
      audit = managed.session.os_cad_capabilities_audit(
          fast_check=post_fast, force_refresh=True
      )
    elif fast_check:
      audit = managed.session.os_cad_capabilities_audit(fast_check=True)
    else:
      audit = managed.session.os_cad_capabilities_audit()
    self._cached_capabilities = dict(audit)
    is_partial = bool(not setup_error and installer_report.get("partial"))
    result: dict[str, Any] = {
        "status": (
            "error" if setup_error else ("partial" if is_partial else "ok")
        ),
        "adapter": self.name,
        "display_name": self.display_name,
        "zero_license_required": True,
        "backend": managed.backend,
        "installer": installer_report,
        "optional_install_advisory": build_optional_install_advisory(
            resolved_venv_path
        ),
        "capabilities_audit": audit,
    }
    if is_partial:
      if installer_report.get("warning"):
        result["warning"] = installer_report["warning"]
      if installer_report.get("error_code"):
        result["partial_error_code"] = installer_report["error_code"]
      if installer_report.get("timeout_phase"):
        result["timeout_phase"] = installer_report["timeout_phase"]
    if installer_report.get("invoked"):
      installer_report["core_only"] = core_only
      installer_report["core_only_defaulted"] = core_only_defaulted
      if core_only_note:
        installer_report["note"] = core_only_note
    if installer_report.get("invoked") or apt_skipped_no_sudo or skip_apt:
      result["apt_skipped_no_sudo"] = apt_skipped_no_sudo
      result["apt_skipped_no_passwordless_sudo"] = apt_skipped_no_sudo
      result["zero_sudo_mode"] = bool(skip_apt or apt_skipped_no_sudo)
    if installer_report.get("invoked"):
      result["core_only"] = core_only
      result["core_only_defaulted"] = core_only_defaulted
      if core_only_note:
        result["core_only_note"] = core_only_note
    if venv_pip_health:
      result["venv_pip_health"] = venv_pip_health
    if setup_error:
      result["error"] = setup_error
      err_code, fail_stage = _classify_venv_setup_error(
          setup_error, installer_report
      )
      inst_error_code = str(installer_report.get("error_code") or "").strip()
      if inst_error_code and inst_error_code not in (
          "pip_install_failed",
          "pip_os_error",
      ):
        result["error_code"] = inst_error_code
      elif err_code not in ("pip_install_failed", "shell_installer_failed"):
        result["error_code"] = err_code
      elif inst_error_code:
        result["error_code"] = inst_error_code
      elif installer_report.get("timed_out"):
        result["error_code"] = "installer_timeout"
      else:
        result.setdefault("error_code", err_code)
      if installer_report.get("timeout_phase"):
        result["timeout_phase"] = installer_report["timeout_phase"]
      if installer_report.get("platform_abi"):
        result["platform_abi"] = installer_report["platform_abi"]
      result.setdefault("failure_stage", fail_stage)
    return result

  def _release_conversation(self, conversation_id: str) -> dict[str, Any]:
    """Closes conversation bridge clients and releases the active session."""
    sc_client = self._solidcraft_clients.pop(conversation_id, None)
    if sc_client is not None:
      sc_client.close()
    bl_client = self._blender_mcp_clients.pop(conversation_id, None)
    if bl_client is not None:
      bl_client.close()
    managed = self._sessions.get(conversation_id)
    if managed is None:
      return {"conversation_id": conversation_id, "was_active": False}
    managed.session.close()
    managed.idle_auto_released = True
    return {
        "conversation_id": conversation_id,
        "was_active": True,
        "backend": managed.backend,
        "local_workspace_dir": managed.session.local_workspace_dir,
        "active_step_path": managed.session.active_step_path,
    }

  def session_control(
      self,
      conversation_id: str,
      action: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Performs session lifecycle ops (`info`, `release`, `switch_backend`, `reload_tools`)."""
    act = action.strip().lower() or "info"
    if act == "info":
      return self.status(conversation_id=conversation_id, probe_workers=True)

    if act == "ensure_tunnel":
      st = self.status(conversation_id=conversation_id, probe_workers=True)
      return {
          "status": "ok",
          "action": "ensure_tunnel",
          "zero_license_required": True,
          "note": (
              "Open-source CAD kernels execute directly without FlexLM/SSH"
              " license tunnels."
          ),
          **st,
      }

    if act == "release":
      rel = self._release_conversation(conversation_id)
      return {"status": "ok", "action": "release", **rel}

    if act == "switch_backend":
      raw_backend = str(params.get("backend") or "").strip().lower()
      if _is_external_mode():
        if (
            ext_err := registry.validate_external_backend(
                raw_backend,
                arg_name="backend",
                allowed=("local",),
                allow_empty=False,
            )
        ) is not None:
          return ext_err
      elif raw_backend not in _VALID_BACKENDS:
        return {
            "status": "error",
            "error": "backend must be 'local', 'cloudtop', or 'xbox'.",
        }
      target_backend = "local" if raw_backend == "cloudtop" else raw_backend
      self._release_conversation(conversation_id)
      managed = self._get_or_create_session(
          conversation_id, backend=target_backend
      )
      return {
          "status": "ok",
          "action": "switch_backend",
          "conversation_id": conversation_id,
          "backend": managed.backend,
          "local_workspace_dir": managed.session.local_workspace_dir,
      }

    if act == "reload_tools":
      self._os_mod, self._source_path = load_opensource_cad_tools_module(
          self._explicit_tools_path, force_reload=True
      )
      self._loaded_mtime = (
          os.path.getmtime(self._source_path)
          if self._source_path and os.path.isfile(self._source_path)
          else 0.0
      )
      self._cached_capabilities = None
      self._rebuild_tool_schemas()
      return {
          "status": "ok",
          "action": "reload_tools",
          "reloaded_source_path": self._source_path,
          "tool_names": sorted(self._tool_names),
      }

    return {"status": "error", "error": f"Unsupported session action {act!r}."}

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    """Returns live health, capability summary, and source-sync metadata."""
    self._maybe_reload_if_stale()
    managed = self._sessions.get(conversation_id)
    active_backend = managed.backend if managed else self._default_backend

    src_mtime_iso = ""
    if self._loaded_mtime > 0:
      src_mtime_iso = datetime.datetime.fromtimestamp(
          self._loaded_mtime, tz=datetime.timezone.utc
      ).isoformat()

    session_summary: dict[str, Any] = {
        "active": False,
        "backend": active_backend,
    }
    if managed is not None:
      sess = managed.session
      session_summary = {
          "active": not managed.idle_auto_released,
          "backend": managed.backend,
          "local_workspace_dir": sess.local_workspace_dir,
          "active_step_path": sess.active_step_path,
          "active_fcstd_path": sess.active_fcstd_path,
          "active_stl_path": sess.active_stl_path,
          "active_pcb_path": sess.active_pcb_path,
          "jobs_completed": sess.jobs_completed,
          "idle_seconds": round(
              _unbiased_working_clock_s() - managed.last_used_monotonic, 1
          ),
          "idle_auto_released": managed.idle_auto_released,
      }

    caps_summary: dict[str, Any] = {}
    if probe_workers:
      if self._cached_capabilities is None:
        probe_sess = (
            managed.session
            if managed is not None
            else self._os_mod.OpenSourceCadStatefulSession(
                scratch_dir=os.path.join(self._scratch_root, "_status_probe"),
                backend=active_backend,
                xbox_exec_prefix=(
                    self._xbox_exec_prefix if active_backend == "xbox" else None
                ),
            )
        )
        self._cached_capabilities = probe_sess.os_cad_capabilities_audit(
            fast_check=True
        )
        if managed is None:
          probe_sess.close()
      caps_summary = {
          "any_kernel_available": self._cached_capabilities.get(
              "any_kernel_available", False
          ),
          "all_kernels_available": self._cached_capabilities.get(
              "all_kernels_available", False
          ),
          "available_kernels": self._cached_capabilities.get(
              "available_kernels", []
          ),
          "missing_kernels": self._cached_capabilities.get(
              "missing_kernels", []
          ),
          "drawing_2d_export_ready": bool(
              self._cached_capabilities.get("drawing_2d_export_ready", False)
          ),
          "install_command": self._cached_capabilities.get(
              "install_command", ""
          ),
      }

    return {
        "adapter": self.name,
        "display_name": self.display_name,
        "needs_setup": False,
        "zero_license_required": True,
        "default_backend": self._default_backend,
        "synced_source_path": self._source_path,
        "synced_source_mtime_utc": src_mtime_iso,
        "loaded_source_mtime_utc": src_mtime_iso,
        "tool_count": len(self._tool_schemas),
        "tools": [t["name"] for t in self._tool_schemas],
        "idle_release_seconds": self._idle_release_s,
        "active_session": session_summary,
        "capabilities_summary": caps_summary,
    }

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts the latest local `.step`/`.stp` or `.kicad_pcb` artifact."""
    del detail_level, component_filter
    managed = self._get_or_create_session(conversation_id)
    track_fn = getattr(managed, "track_in_flight", None)
    with track_fn() if callable(track_fn) else contextlib.nullcontext():
      raw_dir = str(
          getattr(managed.session, "local_workspace_dir", "")
          or getattr(managed.session, "work_dir", "")
          or ""
      ).strip()
      work_dir = pathlib.Path(raw_dir) if raw_dir else None
      if work_dir is None or not work_dir.is_dir():
        return {
            "status": "error",
            "ok": False,
            "error": "No open-source CAD workspace files exist yet.",
        }
      # pylint: disable=g-import-not-at-top
      import model_db as _mdb
      # pylint: enable=g-import-not-at-top
      cands = sorted(
          (
              p
              for p in work_dir.iterdir()
              if p.is_file()
              and p.suffix.lower() in (".step", ".stp", ".kicad_pcb")
          ),
          key=lambda p: p.stat().st_mtime,
          reverse=True,
      )
      for cand in cands:
        if cand.suffix.lower() in (".step", ".stp"):
          snap = _mdb.extract_step_to_snapshot(str(cand), max_faces=max_faces)
          if snap is not None:
            return snap
        elif cand.suffix.lower() == ".kicad_pcb":
          snap = _mdb.extract_kicad_pcb_to_snapshot(str(cand))
          if snap is not None:
            return snap
      return {
          "status": "error",
          "ok": False,
          "error": (
              "No indexable .step/.stp or .kicad_pcb file found in the active "
              "open-source session directory; pass file_path=... to index a "
              "specific file."
          ),
      }

  def reap_idle_sessions(self) -> list[str]:
    """Releases conversation sessions idle longer than `idle_release_s`."""
    if self._idle_release_s <= 0:
      return []
    reaped: list[str] = []
    for conv_id, managed in list(self._sessions.items()):

      def _close_conv(cid: str = conv_id, sess: Any = managed.session) -> None:
        sc_client = self._solidcraft_clients.pop(cid, None)
        if sc_client is not None:
          sc_client.close()
        bl_client = self._blender_mcp_clients.pop(cid, None)
        if bl_client is not None:
          bl_client.close()
        sess.close()

      if managed.try_reap_if_idle(
          idle_release_s=self._idle_release_s,
          close_fn=_close_conv,
      ):
        reaped.append(conv_id)
    return reaped

  def close_all(self) -> None:
    """Releases all active sessions held by this adapter."""
    for sc_client in self._solidcraft_clients.values():
      sc_client.close()
    self._solidcraft_clients.clear()
    for bl_client in self._blender_mcp_clients.values():
      bl_client.close()
    self._blender_mcp_clients.clear()
    for managed in self._sessions.values():
      managed.session.close()
    self._sessions.clear()
