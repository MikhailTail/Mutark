"""Shared cross-platform OpenCASCADE (`OCP` / `build123d`) Python venv resolver.

Pure-stdlib helper shared across `model_db`, `cad_checks.visual_diff`, and
adapter harnesses so OCCT interpreter discovery stays consistent across Windows
and POSIX hosts without duplicating resolution logic.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import types
from typing import Any

_OCCT_PYTHON_ENV_VARS: tuple[str, ...] = (
    "GEMCAD_OPENSOURCE_PYTHON",
    "GEMCAD_CAD_VENV_PYTHON",
)
_OCCT_VENV_ENV_VARS: tuple[str, ...] = (
    "GEMCAD_CAD_VENV",
    "GEMCAD_OS_VENV",
)
_OCCT_DATA_DIR_ENV_VARS: tuple[str, ...] = (
    "GEMCAD_DATA_DIR",
    "ANTIGRAVITY_PLUGIN_DATA",
    "PLUGIN_DATA",
)
_POSIX_SYSTEM_OCCT_VENV_DIRS: tuple[pathlib.Path, ...] = (
    pathlib.Path("/opt/cad-venv"),
    pathlib.Path("/opt/gemcad_opensource_venv"),
)
_WINDOWS_POOL_OCCT_VENV_DIRS: tuple[pathlib.Path, ...] = (
    pathlib.Path("C:/cad_pool/venv"),
    pathlib.Path("C:/cad_pool/gemcad_venv"),
)
_MISSING_OCCT_MODULE_RE = re.compile(
    r"(?:no\s+module\s+named\s+['\"]?(?:ocp|build123d)(?:\.[^'\"\s]*)?['\"]?"
    r"|modulenotfounderror\s*:[^\n]*\bocp\b)",
    re.IGNORECASE,
)
CORE_CAD_IMPORT_PACKAGES: frozenset[str] = frozenset({
    "build123d",
    "OCP",
    "scipy",
    "numpy",
    "ezdxf",
    "trimesh",
    "manifold3d",
    "shapely",
    "matplotlib",
    "contourpy",
    "kiwisolver",
})
EXTENDED_CAD_IMPORT_PACKAGES: frozenset[str] = frozenset({
    "cadquery",
    "networkx",
    "pyvista",
    "bd_warehouse",
    "coacd",
    "pillow",
    "rtree",
    "pypdf",
    "pypdfium2",
    "kiutils",
    "skidl",
    "kinparse",
    "casadi",
    "nlopt",
    "vtk",
})
ALLOWLISTED_IMPORT_PACKAGES: Mapping[str, str] = types.MappingProxyType({
    **{
        pkg.lower(): pkg
        for pkg in CORE_CAD_IMPORT_PACKAGES | EXTENDED_CAD_IMPORT_PACKAGES
    },
    "pil": "pillow",
    "vtkmodules": "vtk",
})
_IMPORT_ERROR_TOKEN_RE = re.compile(r"\b(?:ModuleNotFoundError|ImportError)\b")
_NO_MODULE_NAMED_RE = re.compile(r"No module named ['\"]([^'\"\s]+)['\"]")
_CANNOT_IMPORT_FROM_RE = re.compile(
    r"cannot import name ['\"][^'\"]+['\"] from"
    r" (?:partially initialized module )?['\"]([^'\"\s]+)['\"]"
)
_BINARY_LOAD_ERROR_RE = re.compile(
    r"(?:dlopen\(|DLL load failed|cannot open shared object"
    r"|Library not loaded|undefined symbol|symbol not found"
    r"|incompatible architecture|wrong architecture)",
    re.IGNORECASE,
)
_DLOPEN_PATH_RE = re.compile(r"dlopen\(([^,)\n]+)")
_SITE_PKG_PATH_RE = re.compile(r"(?:site|dist)-packages[/\\]([A-Za-z0-9_]+)")
_TB_IMPORT_LINE_RE = re.compile(
    r"^\s*(?:from|import)\s+([A-Za-z0-9_]+)\b", re.MULTILINE
)
_PATH_SPLIT_RE = re.compile(r"[/\\]")
_MODULE_PROBE_LOCK = threading.Lock()
_MODULE_PROBE_CACHE: dict[tuple[str, str, str], bool] = {}


def _expand_user_path(
    raw_path: str,
    home_dir: pathlib.Path | None,
    *,
    is_windows: bool = False,
) -> pathlib.Path | None:
  r"""Expands `raw_path` against `home_dir` or the active user home.

  Normalizes Windows backslashes in `~\a\b` paths (and whenever `is_windows`
  is True) so nested Windows paths resolve cleanly on both native Windows and
  simulated POSIX test environments.

  Args:
    raw_path: Raw filesystem path string, possibly starting with `~`.
    home_dir: Optional user home override, or `None` to use
      `pathlib.Path.home()`.
    is_windows: Whether Windows path normalization should be applied.

  Returns:
    Expanded `pathlib.Path`, or `None` if `~` expansion cannot resolve a home
    directory.
  """
  if raw_path == "~" or raw_path.startswith(("~/", "~\\")):
    base_home = home_dir
    if base_home is None:
      try:
        base_home = pathlib.Path.home()
      except RuntimeError:
        return None
    rel = raw_path[2:]
    if is_windows or raw_path.startswith("~\\"):
      rel = rel.replace("\\", "/")
    rel = rel.lstrip("/")
    return base_home / rel if rel else base_home

  normalized = raw_path.replace("\\", "/") if is_windows else raw_path
  if normalized.startswith("~"):
    try:
      return pathlib.Path(normalized).expanduser()
    except RuntimeError:
      return None
  return pathlib.Path(normalized)


def _is_usable_python_executable(
    path: pathlib.Path, *, is_windows: bool
) -> bool:
  """Returns True if `path` is an existing usable Python executable."""
  try:
    if not path.is_file():
      return False
    return is_windows or os.access(path, os.X_OK)
  except OSError:
    return False


def _anchor_path(path: pathlib.Path) -> str:
  """Returns an absolute path string without dereferencing symlinks."""
  try:
    return str(path.absolute())
  except OSError:
    return str(path)


def _venv_python_candidates(
    venv_dir: pathlib.Path, *, is_windows: bool
) -> tuple[pathlib.Path, ...]:
  """Returns platform-appropriate Python executable paths inside `venv_dir`."""
  if is_windows:
    return (
        venv_dir / "Scripts" / "python.exe",
        venv_dir / "python.exe",
    )
  return (
      venv_dir / "bin" / "python3",
      venv_dir / "bin" / "python",
  )


def _windows_apps_stub_or_unusable(
    path: pathlib.Path, *, is_windows: bool
) -> bool:
  """Returns True when `path` is a Microsoft Store WindowsApps alias."""
  if not is_windows:
    return False
  return "windowsapps" in str(path).lower()


def _python_interpreter_fingerprint(python_exe: str) -> str:
  """Returns a `(realpath, mtime, size, pyvenv.cfg)` cache key."""
  try:
    real_p = os.path.realpath(python_exe)
    st = os.stat(real_p)
    parts = [f"{real_p}|{st.st_mtime_ns}|{st.st_size}"]
    cfg_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(python_exe))),
        "pyvenv.cfg",
    )
    if os.path.isfile(cfg_path):
      try:
        cst = os.stat(cfg_path)
        parts.append(f"cfg:{cst.st_mtime_ns}:{cst.st_size}")
      except OSError:
        pass
    return ";".join(parts)
  except OSError:
    return ""


def iter_occt_python_candidates(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
    include_extended_fallbacks: bool = False,
) -> tuple[str, ...]:
  r"""Returns candidate Python executables in priority order.

  Priority order:
    1. Explicit Python executable env overrides (`GEMCAD_OPENSOURCE_PYTHON`,
       `GEMCAD_CAD_VENV_PYTHON`).
    2. Explicit venv directory env overrides (`GEMCAD_CAD_VENV`,
       `GEMCAD_OS_VENV`).
    3. Plugin/data directory venvs (`${GEMCAD_DATA_DIR}/venv`,
       `${ANTIGRAVITY_PLUGIN_DATA}/venv`, `${PLUGIN_DATA}/venv`).
    4. OS-default user venvs (`%LOCALAPPDATA%\gemcad\venv` on Windows,
       `~/.cache/gemcad/venv`, and legacy `~/.gemini/gemcad_cad_venv`).
    5. POSIX system container fallback (`/opt/cad-venv` or `system_venv_dirs`)
       when not on Windows.
    6. When `include_extended_fallbacks=True`: `~/.local/share/
       gemcad_opensource_venv`, `/opt/gemcad_opensource_venv` (POSIX) or
       `C:\cad_pool\{venv,gemcad_venv}` (Windows), `sys.executable`, and `PATH`
       `python3`/`python`.

  Args:
    env: Optional environment variable mapping (defaults to `os.environ`).
    home_dir: Optional user home override.
    is_windows: Optional Windows platform flag override.
    system_venv_dirs: Optional extra system venv roots on POSIX.
    include_extended_fallbacks: Whether to include extended fallback paths,
      `sys.executable`, and `PATH` interpreters.

  Returns:
    Deduplicated tuple of existing candidate Python executable paths.
  """
  env_map = os.environ if env is None else env
  win = (os.name == "nt") if is_windows is None else is_windows
  home_override = pathlib.Path(home_dir) if home_dir is not None else None

  resolved_cands: list[str] = []
  seen_keys: set[str] = set()

  def _add_if_usable(cand: pathlib.Path | None) -> None:
    if cand is None or _windows_apps_stub_or_unusable(cand, is_windows=win):
      return
    if not _is_usable_python_executable(cand, is_windows=win):
      return
    anchored = _anchor_path(cand)
    try:
      real_key = os.path.normcase(os.path.realpath(anchored))
    except OSError:
      real_key = os.path.normcase(anchored)
    if real_key in seen_keys:
      return
    seen_keys.add(real_key)
    resolved_cands.append(anchored)

  for env_key in _OCCT_PYTHON_ENV_VARS:
    raw = env_map.get(env_key, "").strip()
    if raw:
      _add_if_usable(_expand_user_path(raw, home_override, is_windows=win))

  venv_roots: list[pathlib.Path] = []
  for env_key in _OCCT_VENV_ENV_VARS:
    raw = env_map.get(env_key, "").strip()
    if raw:
      expanded = _expand_user_path(raw, home_override, is_windows=win)
      if expanded is not None:
        venv_roots.append(expanded)

  for env_key in _OCCT_DATA_DIR_ENV_VARS:
    raw = env_map.get(env_key, "").strip()
    if raw:
      expanded = _expand_user_path(raw, home_override, is_windows=win)
      if expanded is not None:
        venv_roots.append(expanded / "venv")

  if win:
    local_app = env_map.get("LOCALAPPDATA", "").strip()
    if local_app:
      expanded_local = _expand_user_path(
          local_app, home_override, is_windows=True
      )
      if expanded_local is not None:
        venv_roots.append(expanded_local / "gemcad" / "venv")

  resolved_home = home_override
  if resolved_home is None:
    try:
      resolved_home = pathlib.Path.home()
    except RuntimeError:
      resolved_home = None
  if resolved_home is not None:
    venv_roots.append(resolved_home / ".cache" / "gemcad" / "venv")
    venv_roots.append(resolved_home / ".gemini" / "gemcad_cad_venv")
    if include_extended_fallbacks:
      venv_roots.append(
          resolved_home / ".local" / "share" / "gemcad_opensource_venv"
      )

  if not win:
    if system_venv_dirs is None:
      eff_system_dirs = (
          _POSIX_SYSTEM_OCCT_VENV_DIRS
          if include_extended_fallbacks
          else _POSIX_SYSTEM_OCCT_VENV_DIRS[:1]
      )
    else:
      eff_system_dirs = tuple(pathlib.Path(d) for d in system_venv_dirs)
    venv_roots.extend(eff_system_dirs)
  elif include_extended_fallbacks and system_venv_dirs is None:
    venv_roots.extend(_WINDOWS_POOL_OCCT_VENV_DIRS)

  for venv_dir in venv_roots:
    for cand in _venv_python_candidates(venv_dir, is_windows=win):
      _add_if_usable(cand)

  if include_extended_fallbacks:
    if env is None and sys.executable:
      _add_if_usable(pathlib.Path(sys.executable))
    raw_path = env_map.get("PATH")
    if raw_path:
      which_names = ("python", "python3") if win else ("python3", "python")
      for bin_name in which_names:
        hit = shutil.which(bin_name, path=raw_path)
        if hit:
          _add_if_usable(pathlib.Path(hit))

  return tuple(resolved_cands)


def resolve_occt_python(
    *,
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> str:
  r"""Returns the highest-priority OpenCASCADE/Build123d Python executable.

  Matched relative paths are anchored via `Path.absolute()` rather than
  `Path.resolve()` so POSIX virtualenv Python symlinks keep `pyvenv.cfg`.

  Args:
    env: Optional environment mapping override, or `None` to use `os.environ`.
    home_dir: Optional home directory override (`str` or `PathLike`), or `None`
      to use `pathlib.Path.home()`.
    is_windows: Optional Windows platform flag override, or `None` to use
      `os.name == "nt"`.
    system_venv_dirs: Optional POSIX system venv directories override, or `None`
      to use `/opt/cad-venv` on POSIX. Ignored when `is_windows` is True.

  Returns:
    Path string to the first usable OCCT Python executable, or `""` if none is
    found.
  """
  candidates = iter_occt_python_candidates(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=system_venv_dirs,
      include_extended_fallbacks=False,
  )
  return candidates[0] if candidates else ""


def is_missing_ocp_error(output_text: str) -> bool:
  """Returns True when subprocess output indicates `OCP`/`build123d` is absent."""
  return bool(_MISSING_OCCT_MODULE_RE.search(str(output_text or "")))


def clear_occt_probe_cache() -> None:
  """Clears cached module import probe results (for tests or env upgrades)."""
  with _MODULE_PROBE_LOCK:
    _MODULE_PROBE_CACHE.clear()


def python_has_module(
    python_exe: str,
    module_name: str = "OCP",
    *,
    timeout_s: float = 5.0,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> bool:
  """Returns True if `python_exe` can import `module_name`, cached per binary."""
  clean_py = str(python_exe or "").strip()
  clean_mod = str(module_name or "").strip()
  if not clean_py or not clean_mod or not clean_mod.isidentifier():
    return False
  if os.sep not in clean_py and "/" not in clean_py and "\\" not in clean_py:
    resolved_bare = shutil.which(clean_py)
    if not resolved_bare:
      return False
    clean_py = resolved_bare
  clean_py = _anchor_path(pathlib.Path(os.path.expanduser(clean_py)))
  use_cache = run_fn is None
  fp = _python_interpreter_fingerprint(clean_py) if use_cache else ""
  cache_key = (clean_py, fp, clean_mod)
  if fp:
    with _MODULE_PROBE_LOCK:
      cached = _MODULE_PROBE_CACHE.get(cache_key)
    if cached is not None:
      return cached
  probe_dir = os.path.dirname(clean_py)
  probe_cwd = (
      probe_dir
      if probe_dir and os.path.isdir(probe_dir)
      else tempfile.gettempdir()
  )
  probe_env = {
      k: v
      for k, v in os.environ.items()
      if not k.upper().startswith("PYTHON") and k != "__PYVENV_LAUNCHER__"
  }
  probe_env["PYTHONSAFEPATH"] = "1"
  probe_env["PYTHONNOUSERSITE"] = "1"
  probe_code = (
      "import sys; "
      "sys.path = [p for p in sys.path if p not in ('', '.')]; "
      f"import {clean_mod}"
  )
  runner = subprocess.run if run_fn is None else run_fn
  min_timeout = 1.0 if run_fn is None else 0.5
  try:
    proc = runner(
        [clean_py, "-c", probe_code],
        cwd=probe_cwd,
        env=probe_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(min_timeout, float(timeout_s)),
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
    )
    ok = proc.returncode == 0
  except (OSError, subprocess.SubprocessError):
    ok = False
  if fp:
    with _MODULE_PROBE_LOCK:
      _MODULE_PROBE_CACHE[cache_key] = ok
  return ok


def find_working_occt_python(
    *,
    failed_python: str = "",
    module_name: str = "OCP",
    env: Mapping[str, str] | None = None,
    home_dir: str | os.PathLike[str] | None = None,
    is_windows: bool | None = None,
    system_venv_dirs: Sequence[str | os.PathLike[str]] | None = None,
) -> str:
  """Finds the first candidate Python able to import `module_name` (`OCP`).

  Used as a clean fallback when the highest-priority venv Python lacks `OCP`
  (for instance a sidecar/cache venv created without CAD wheels) while another
  local CAD runtime on the machine already has `OCP` installed.

  Args:
    failed_python: Python executable already proven to lack `module_name`.
    module_name: Python module required (defaults to `"OCP"`).
    env: Optional environment variable mapping.
    home_dir: Optional user home override.
    is_windows: Optional Windows platform flag override.
    system_venv_dirs: Optional extra system venv roots on POSIX.

  Returns:
    Path to the first working Python executable, or `""` if none import
    `module_name`.
  """
  skip_keys: set[str] = set()
  clean_failed = str(failed_python or "").strip()
  if clean_failed:
    skip_keys.add(os.path.normcase(os.path.abspath(clean_failed)))
    with _MODULE_PROBE_LOCK:
      fp = _python_interpreter_fingerprint(clean_failed)
      if fp and str(module_name or "").strip().isidentifier():
        _MODULE_PROBE_CACHE[(clean_failed, fp, str(module_name).strip())] = (
            False
        )
    try:
      skip_keys.add(os.path.normcase(os.path.realpath(clean_failed)))
    except OSError:
      pass

  for cand in iter_occt_python_candidates(
      env=env,
      home_dir=home_dir,
      is_windows=is_windows,
      system_venv_dirs=system_venv_dirs,
      include_extended_fallbacks=True,
  ):
    cand_keys = {os.path.normcase(os.path.abspath(cand))}
    try:
      cand_keys.add(os.path.normcase(os.path.realpath(cand)))
    except OSError:
      pass
    if cand_keys & skip_keys:
      continue
    if python_has_module(cand, module_name):
      return cand
  return ""


def run_occt_script_with_ocp_fallback(
    initial_python: str,
    build_cmd: Callable[[str], Sequence[str]],
    *,
    run_fn: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    module_name: str = "OCP",
    output_file_path: str = "",
    **run_kwargs: Any,
) -> tuple[subprocess.CompletedProcess[Any], str, bool]:
  """Runs an OCCT subprocess and retries once if `OCP` is missing in `initial_python`.

  Args:
    initial_python: Primary Python executable to invoke first.
    build_cmd: Callable turning a Python executable path into an argv sequence.
    run_fn: Optional subprocess runner override (defaults to `subprocess.run`).
    module_name: Required OCCT module name for fallback probing.
    output_file_path: Optional expected output file path to treat missing output
      as a candidate missing-module failure.
    **run_kwargs: Keyword arguments forwarded to `run_fn` / `subprocess.run`.

  Returns:
    `(completed_proc, used_python, missing_ocp_without_fallback)` where
    `missing_ocp_without_fallback` is True only when `initial_python` failed due
    to a missing `OCP`/`build123d` module and no other candidate Python with
    `module_name` was found.
  """

  def _invoke(py_path: str) -> subprocess.CompletedProcess[Any]:
    cmd = list(build_cmd(py_path))
    if run_fn is not None:
      return run_fn(cmd, **run_kwargs)
    kw: dict[str, Any] = dict(run_kwargs)
    chk = bool(kw.pop("check", False))
    return subprocess.run(cmd, check=chk, **kw)

  used_py = str(initial_python or "").strip()
  proc = _invoke(used_py)
  out_missing = bool(output_file_path) and not os.path.isfile(output_file_path)
  if proc.returncode == 0 and not out_missing:
    return proc, used_py, False
  combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
  if not is_missing_ocp_error(combined):
    return proc, used_py, False
  fallback_py = find_working_occt_python(
      failed_python=used_py,
      module_name=module_name,
  )
  if not fallback_py:
    return proc, used_py, True
  retry_proc = _invoke(fallback_py)
  return retry_proc, fallback_py, False


def _extract_allowlisted_pkg_from_dlopen_path(path_text: str) -> str:
  """Extracts an allowlisted package token from a `dlopen(...)` library path."""
  site_matches = _SITE_PKG_PATH_RE.findall(path_text)
  for seg in reversed(site_matches):
    canonical = ALLOWLISTED_IMPORT_PACKAGES.get(seg.lower())
    if canonical is not None:
      return canonical
  for seg in reversed(_PATH_SPLIT_RE.split(path_text)):
    canonical = ALLOWLISTED_IMPORT_PACKAGES.get(seg.strip().lower())
    if canonical is not None:
      return canonical
  return ""


def classify_import_error_dependency(error_text: str) -> tuple[str, str, str]:
  """Extracts allowlisted `(package, error_code, remediation)` on import errors.

  Strictly validates extracted package names against
  `ALLOWLISTED_IMPORT_PACKAGES`
  so arbitrary user module names, filenames, or paths never leak into
  `missing_dependency`. Distinguishes missing optional extended packages from
  partial/corrupted core CAD/scientific venv wheels (`cannot import name`,
  `dlopen`/shared-library load failures, or missing internal submodules).

  Args:
    error_text: Combined stderr/stdout/error/traceback text to inspect.

  Returns:
    Tuple `(package, error_code, remediation)` where all three strings are empty
    when `error_text` is not an import error or references a non-allowlisted
    module.
  """
  if not error_text or _IMPORT_ERROR_TOKEN_RE.search(error_text) is None:
    return ("", "", "")

  pkg = ""
  is_broken = False
  no_mod_matches = _NO_MODULE_NAMED_RE.findall(error_text)
  cannot_matches = _CANNOT_IMPORT_FROM_RE.findall(error_text)
  if no_mod_matches:
    raw_mod = no_mod_matches[-1].strip()
    top = raw_mod.split(".", 1)[0].lower()
    pkg = ALLOWLISTED_IMPORT_PACKAGES.get(top, "")
    is_broken = bool(pkg and "." in raw_mod)
  elif cannot_matches:
    raw_mod = cannot_matches[-1].strip()
    top = raw_mod.split(".", 1)[0].lower()
    pkg = ALLOWLISTED_IMPORT_PACKAGES.get(top, "")
    is_broken = bool(pkg)
  elif _BINARY_LOAD_ERROR_RE.search(error_text) is not None:
    is_broken = True
    dlopen_paths = _DLOPEN_PATH_RE.findall(error_text)
    if dlopen_paths:
      for dl_path in reversed(dlopen_paths):
        pkg = _extract_allowlisted_pkg_from_dlopen_path(dl_path)
        if pkg:
          break
      if not pkg:
        return ("", "", "")
    else:
      for pat in (_SITE_PKG_PATH_RE, _TB_IMPORT_LINE_RE):
        for seg in reversed(pat.findall(error_text)):
          canonical = ALLOWLISTED_IMPORT_PACKAGES.get(seg.lower())
          if canonical is not None:
            pkg = canonical
            break
        if pkg:
          break

  if not pkg:
    return ("", "", "")

  if is_broken:
    if pkg in CORE_CAD_IMPORT_PACKAGES:
      return (
          pkg,
          "broken_cad_venv_package",
          (
              f"Core package `{pkg}` failed to import (partial or corrupted"
              " wheel in the CAD venv). Run"
              ' `gemcad_setup(adapter="opensource", force=True)` to repair the'
              " venv wheels."
          ),
      )
    return (
        pkg,
        "broken_cad_venv_package",
        (
            f"Extended package `{pkg}` failed to import (partial or corrupted"
            ' wheel in the CAD venv). Run `gemcad_setup(adapter="opensource",'
            " core_only=False, force=True)` to repair core dependencies, or"
            " remove the CAD venv directory and re-run"
            ' `gemcad_setup(adapter="opensource", core_only=False)` if the'
            " extended wheel itself is corrupted."
        ),
    )

  if pkg in EXTENDED_CAD_IMPORT_PACKAGES:
    return (
        pkg,
        "missing_cad_package",
        (
            f"Optional extended package `{pkg}` is not installed in the CAD"
            ' venv. Run `gemcad_setup(adapter="opensource", core_only=False)`'
            " to install extended packages, or use Python standard-library"
            " alternatives."
        ),
    )

  return (
      pkg,
      "missing_cad_package",
      (
          f"Core package `{pkg}` is missing from the CAD venv. Run"
          ' `gemcad_setup(adapter="opensource", force=True)` to install or'
          " repair core CAD wheels."
      ),
  )
