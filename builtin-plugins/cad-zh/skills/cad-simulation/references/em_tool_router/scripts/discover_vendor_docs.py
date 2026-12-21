#!/usr/bin/env python3
"""Dynamically discovers local EDA vendor installs and documentation paths.

Stdlib-only CLI and library for locating vendor documentation already installed
on the user's machine (plus live runtime introspection commands and stable
official portals) without bundling proprietary vendor documentation or relying
on hardcoded release years or drive letters.

Discovery order per vendor:
  1. Explicit `--install-dir` override (requires a single specific vendor).
  2. Standard vendor environment variables (`AEDT_INSTALL_DIR`, `ANSYSEM_ROOT*`,
     `AWP_ROOT*`, `HPEESOF_DIR`, `ADS_INSTALL_DIR`, `SIGRITY_INSTALL_DIR`,
     `SIGRITY_HOME`, `SIGRITY_ROOT`, `SIGRITY_EDA_DIR`, `CDSROOT`,
     `CST_INSTALL_DIR`, `CST_STUDIO_DIR`).
  3. Executables found on `PATH` via `shutil.which` (walking up to the install
     root).
  4. Windows Registry `Uninstall` keys (`InstallLocation` / `DisplayIcon`) when
     running on Windows.
  5. Dynamic OS search roots derived from `%ProgramFiles%`,
     `%ProgramFiles(x86)%`, mounted Windows drive letters, `/opt`,
     `/usr/local`, and `$HOME`.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
import ctypes
import dataclasses
import importlib
import json
import os
import pathlib
import re
import shutil
import string
import sys
from typing import Any

VENDORS: tuple[str, ...] = ("ansys", "sigrity", "ads", "cst")

_ANSI_OR_VERSION_SPLIT_RE = re.compile(r"(\d+)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_SEARCHABLE_SUFFIXES: frozenset[str] = frozenset({
    ".txt",
    ".md",
    ".html",
    ".htm",
    ".rst",
    ".py",
    ".tcl",
    ".json",
})


@dataclasses.dataclass(frozen=True)
class VendorSpec:
  """Dynamic discovery metadata for one commercial EM/EDA vendor."""

  key: str
  display_name: str
  env_exact: tuple[str, ...]
  env_prefixes: tuple[str, ...]
  path_executables: tuple[str, ...]
  registry_keywords: tuple[str, ...]
  windows_parent_globs: tuple[str, ...]
  posix_parent_globs: tuple[str, ...]
  doc_rel_globs: tuple[str, ...]
  live_introspection: tuple[str, ...]
  online_portals: tuple[str, ...]


VENDOR_SPECS: Mapping[str, VendorSpec] = {
    "ansys": VendorSpec(
        key="ansys",
        display_name="Ansys Electronics Desktop (AEDT / PyAEDT / PyEDB)",
        env_exact=("AEDT_INSTALL_DIR",),
        env_prefixes=(
            "ANSYSEM_ROOT",
            "ANSYSEM_PY_CLIENT_ROOT",
            "ANSYSEMSV_ROOT",
            "AWP_ROOT",
        ),
        path_executables=(
            "ansysedt",
            "ansysedt.exe",
            "siwave_ng",
            "siwave_ng.exe",
        ),
        registry_keywords=("ansys electronics", "ansysem", "ansys inc"),
        windows_parent_globs=(
            "AnsysEM/v*",
            "AnsysEM/AnsysEM*",
            "ANSYS Inc/v*/AnsysEM",
            "ANSYS Inc/v*/v*/AnsysEM",
            "ANSYS Inc/AnsysEM*",
        ),
        posix_parent_globs=(
            "AnsysEM/v*",
            "AnsysEM/v*/v*/AnsysEM",
            "ansys_inc/v*/AnsysEM",
            "ansys_inc/v*/v*/AnsysEM",
            "AnsysEM*",
        ),
        doc_rel_globs=(
            "Help",
            "Help/*Scripting*.pdf",
            "Help/Edb/*.chm",
            "../Help",
            "commonfiles/CPython/*/winx64/Release/python/Lib/site-packages",
            "commonfiles/CPython/*/linx64/Release/python/lib/python*/site-packages",
        ),
        live_introspection=(
            'python3 -c "import inspect, ansys.aedt.core as a; print(dir(a))"',
            'python3 -c "import inspect, pyedb; help(pyedb.Edb)"',
            "ansysedt -help",
        ),
        online_portals=(
            "https://aedt.docs.pyansys.com/",
            "https://edb.docs.pyansys.com/",
            "https://github.com/ansys/pyaedt",
            "https://github.com/ansys/pyedb",
        ),
    ),
    "sigrity": VendorSpec(
        key="sigrity",
        display_name="Cadence Sigrity / Clarity 3D / Celsius",
        env_exact=(
            "SIGRITY_INSTALL_DIR",
            "SIGRITY_LINUX_INSTALL_DIR",
            "SIGRITY_HOME",
            "SIGRITY_ROOT",
            "SIGRITY_EDA_DIR",
            "CDS_SPB_ROOT",
            "CDSROOT",
        ),
        env_prefixes=(),
        path_executables=(
            "PowerSI.exe",
            "PowerDC.exe",
            "Clarity3DLayout.exe",
            "powersi",
            "powerdc",
            "clarity3dlayout",
        ),
        registry_keywords=(
            "sigrity",
            "cadence sigrity",
            "clarity 3d",
            "celsius",
        ),
        windows_parent_globs=(
            "Cadence/Sigrity*",
            "Cadence/SIGRITY*",
            "Sigrity*",
        ),
        posix_parent_globs=(
            "cadence/SIGRITY*",
            "cadence/Sigrity*",
            "cadence/sigrity*",
            "SIGRITY*",
            "Sigrity*",
        ),
        doc_rel_globs=(
            "doc",
            "tools/doc",
            "share/XcitePI/config/TclCmdHelp.txt",
            "share/doc",
        ),
        live_introspection=(
            "Tcl interactive/batch: `info commands sigrity::*`",
            (
                "CLI help: `PowerSI.exe -h` / `PowerDC.exe -h` /"
                " `Clarity3DLayout.exe -h`"
            ),
        ),
        online_portals=("https://support.cadence.com/",),
    ),
    "ads": VendorSpec(
        key="ads",
        display_name="Keysight Advanced Design System (ADS / Momentum / RFPro)",
        env_exact=("ADS_INSTALL_DIR", "HPEESOF_DIR"),
        env_prefixes=(),
        path_executables=("ads.exe", "hpeesofsim.exe", "ads", "hpeesofsim"),
        registry_keywords=(
            "advanced design system",
            "keysight ads",
            "pathwave ads",
        ),
        windows_parent_globs=(
            "Keysight/ADS*",
            "ADS*",
        ),
        posix_parent_globs=(
            "keysight/ADS*",
            "Keysight/ADS*",
            "ADS*",
        ),
        doc_rel_globs=(
            "doc",
            "doc/python",
            "doc/ads",
            "fem/*/doc",
            "tcd/*/docs",
            "tools/python/Lib/site-packages/keysight",
        ),
        live_introspection=(
            (
                "Native vendor MCP (when installed): `ads-mcp` `search_docs` /"
                " `get_docs`"
            ),
            'ADS Python: `python -c "import keysight.ads.de as de; help(de)"`',
            "CLI help: `hpeesofsim -h`",
        ),
        online_portals=("https://www.keysight.com/",),
    ),
    "cst": VendorSpec(
        key="cst",
        display_name="Dassault Systemes CST Studio Suite / IdEM",
        env_exact=("CST_INSTALL_DIR", "CST_STUDIO_DIR"),
        env_prefixes=(),
        path_executables=(
            "CST DESIGN ENVIRONMENT_AMD64.exe",
            "CST DESIGN ENVIRONMENT.exe",
            "cst_design_environment",
        ),
        registry_keywords=("cst studio suite", "simulia cst"),
        windows_parent_globs=(
            "CST Studio Suite*",
            "Dassault Systemes/CST Studio Suite*",
        ),
        posix_parent_globs=(
            "CST_Studio_Suite*",
            "CST*",
            "dassault/CST*",
        ),
        doc_rel_globs=(
            "Online Help",
            "Online Help/Python",
            "Online Help/mergedProjects",
            "AMD64/python_cst_libraries",
            "Library/Python",
        ),
        live_introspection=(
            (
                'CST Python: `python -c "import cst.interface, cst.results,'
                ' cst.eda; help(cst.interface)"`'
            ),
            "CLI help: `idemmp_fit.exe -help` (use `-help`, not `-h`)",
        ),
        online_portals=("https://www.3ds.com/",),
    ),
}


def natural_sort_key(value: str) -> list[int | str]:
  """Sorts paths/versions naturally so newer numeric versions sort higher."""
  parts = _ANSI_OR_VERSION_SPLIT_RE.split(value.lower())
  return [int(p) if p.isdigit() else p for p in parts]


def _windows_logical_drives() -> list[pathlib.Path]:
  """Returns mounted Windows drive roots without hardcoding `C:`."""
  if os.name != "nt":
    return []
  drives: list[pathlib.Path] = []
  try:
    bitmask = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    for idx, letter in enumerate(string.ascii_uppercase):
      if bitmask & (1 << idx):
        drives.append(pathlib.Path(f"{letter}:\\"))
  except Exception:  # pylint: disable=broad-exception-caught
    sys_drive = os.environ.get("SystemDrive", "C:").rstrip("\\/")
    drives.append(pathlib.Path(f"{sys_drive}\\"))
  return drives


def _candidate_base_dirs(
    env: Mapping[str, str], *, is_windows: bool
) -> list[pathlib.Path]:
  """Builds dynamic search base directories from OS env and mounted roots."""
  bases: list[pathlib.Path] = []
  seen: set[str] = set()

  def _add(raw: str | pathlib.Path) -> None:
    if not raw:
      return
    p = pathlib.Path(raw).expanduser()
    key = os.path.normcase(str(p))
    if key not in seen:
      seen.add(key)
      bases.append(p)

  if is_windows:
    for env_key in ("ProgramFiles", "PROGRAMFILES", "ProgramFiles(x86)"):
      val = env.get(env_key, "").strip()
      if val:
        _add(val)
    for drive in _windows_logical_drives():
      _add(drive)
      _add(drive / "Program Files")
      _add(drive / "Program Files (x86)")
  else:
    home = env.get("HOME", "").strip()
    if home:
      _add(home)
    _add("/opt")
    _add("/usr/local")
  return bases


def _walk_up_to_install_root(exe_path: pathlib.Path) -> pathlib.Path:
  """Infers an installation root directory from a discovered executable."""
  cur = exe_path.resolve().parent
  for _ in range(4):
    low = cur.name.lower()
    if low in ("bin", "amd64", "win64", "lnx86", "tools", "tools.lnx86", "exe"):
      if cur.parent != cur:
        cur = cur.parent
        continue
    break
  return cur


def _discover_from_windows_registry(keywords: Sequence[str]) -> list[str]:
  """Queries Windows Uninstall registry keys for matching InstallLocations."""
  if os.name != "nt":
    return []
  winreg: Any = None
  try:
    winreg = importlib.import_module("winreg")
  except ImportError:
    return []
  if winreg is None:
    return []
  roots: list[str] = []
  uninstall_paths = (
      (
          winreg.HKEY_LOCAL_MACHINE,
          r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
      ),
      (
          winreg.HKEY_LOCAL_MACHINE,
          r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall",
      ),
      (
          winreg.HKEY_CURRENT_USER,
          r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall",
      ),
  )
  low_kws = tuple(k.lower() for k in keywords)
  for hive, subkey in uninstall_paths:
    try:
      with winreg.OpenKey(hive, subkey) as key:
        idx = 0
        while True:
          name = ""
          try:
            name = winreg.EnumKey(key, idx)
          except OSError:
            break
          idx += 1
          try:
            with winreg.OpenKey(key, name) as entry:
              disp = ""
              loc = ""
              try:
                disp = str(winreg.QueryValueEx(entry, "DisplayName")[0])
              except OSError:
                pass
              if not any(kw in disp.lower() for kw in low_kws):
                continue
              try:
                loc = str(
                    winreg.QueryValueEx(entry, "InstallLocation")[0]
                ).strip()
              except OSError:
                pass
              if loc and os.path.isdir(loc):
                roots.append(loc)
          except OSError:
            continue
    except OSError:
      continue
  return roots


def discover_vendor_install_roots(
    vendor: str,
    *,
    explicit_install_dir: str = "",
    env: Mapping[str, str] | None = None,
    extra_search_bases: Sequence[pathlib.Path] | None = None,
    is_windows: bool | None = None,
) -> list[str]:
  """Discovers installation roots for `vendor` without hardcoded years/drives."""
  if vendor not in VENDOR_SPECS:
    raise ValueError(f"Unknown vendor {vendor!r}; expected one of {VENDORS}")
  spec = VENDOR_SPECS[vendor]
  source_env = os.environ if env is None else env
  win = (os.name == "nt") if is_windows is None else is_windows

  found: list[str] = []
  seen: set[str] = set()

  def _record(candidate: str | pathlib.Path) -> None:
    if not candidate:
      return
    p = pathlib.Path(candidate).expanduser()
    try:
      if not p.is_dir():
        return
      resolved = str(p.resolve())
    except OSError:
      return
    key = os.path.normcase(resolved)
    if key not in seen:
      seen.add(key)
      found.append(resolved)

  # 1. Explicit caller override.
  if explicit_install_dir.strip():
    _record(explicit_install_dir.strip())

  # 2. Environment variables (exact + versioned prefixes like ANSYSEM_ROOT*).
  for env_key in spec.env_exact:
    val = source_env.get(env_key, "").strip()
    if val:
      _record(val)
  for env_key, val in sorted(
      source_env.items(),
      key=lambda kv: natural_sort_key(kv[0]),
      reverse=True,
  ):
    if any(env_key.startswith(pref) for pref in spec.env_prefixes):
      clean = val.strip()
      if clean:
        if env_key.startswith("AWP_ROOT"):
          aedt_sub = pathlib.Path(clean) / "AnsysEM"
          if aedt_sub.is_dir():
            _record(aedt_sub)
        _record(clean)

  # 3. Active PATH executables (`shutil.which`).
  path_env = source_env.get("PATH") or source_env.get("Path") or ""
  if path_env:
    for exe_name in spec.path_executables:
      hit = shutil.which(exe_name, path=path_env)
      if hit:
        _record(_walk_up_to_install_root(pathlib.Path(hit)))

  # 4. Windows Registry Uninstall entries (live Windows only).
  if win and env is None and extra_search_bases is None:
    for reg_root in _discover_from_windows_registry(spec.registry_keywords):
      _record(reg_root)

  # 5. Dynamic OS search roots.
  bases = (
      list(extra_search_bases)
      if extra_search_bases is not None
      else _candidate_base_dirs(source_env, is_windows=win)
  )
  globs = spec.windows_parent_globs if win else spec.posix_parent_globs
  discovered_glob: list[str] = []
  for base in bases:
    if not base.is_dir():
      continue
    for pat in globs:
      try:
        for match in base.glob(pat):
          if match.is_dir():
            discovered_glob.append(str(match))
      except OSError:
        continue
  for hit in sorted(discovered_glob, key=natural_sort_key, reverse=True):
    _record(hit)

  return found


def discover_local_doc_paths(
    vendor: str,
    install_roots: Sequence[str],
) -> list[str]:
  """Finds existing documentation paths relative to discovered install roots."""
  spec = VENDOR_SPECS[vendor]
  doc_paths: list[str] = []
  seen: set[str] = set()
  for root_str in install_roots:
    root = pathlib.Path(root_str)
    if not root.is_dir():
      continue
    for rel_glob in spec.doc_rel_globs:
      try:
        matches = sorted(
            root.glob(rel_glob), key=lambda p: natural_sort_key(str(p))
        )
      except OSError:
        continue
      for match in matches:
        if match.exists():
          resolved = str(match.resolve())
          key = os.path.normcase(resolved)
          if key not in seen:
            seen.add(key)
            doc_paths.append(resolved)
  return doc_paths


def search_local_docs(
    doc_paths: Sequence[str],
    query: str,
    *,
    max_matches: int = 20,
    max_files_scanned: int = 2000,
) -> list[dict[str, Any]]:
  """Searches locally discovered text/HTML/Python doc files for `query`."""
  q = query.strip()
  if not q:
    return []
  pattern = re.compile(re.escape(q), re.IGNORECASE)
  results: list[dict[str, Any]] = []
  scanned = 0

  def _iter_files(paths: Iterable[str]) -> Iterable[pathlib.Path]:
    seen_files: set[str] = set()
    for raw in paths:
      p = pathlib.Path(raw)
      if p.is_file():
        key = os.path.normcase(str(p.resolve()))
        if key not in seen_files:
          seen_files.add(key)
          yield p
      elif p.is_dir():
        for dirpath, dirnames, filenames in os.walk(p):
          dirnames.sort()
          for fn in sorted(filenames):
            fp = pathlib.Path(dirpath) / fn
            if fp.suffix.lower() in _SEARCHABLE_SUFFIXES:
              key = os.path.normcase(str(fp.resolve()))
              if key not in seen_files:
                seen_files.add(key)
                yield fp

  for fp in _iter_files(doc_paths):
    if scanned >= max_files_scanned or len(results) >= max_matches:
      break
    scanned += 1
    try:
      if fp.stat().st_size > 2_000_000:
        continue
      text = fp.read_text(encoding="utf-8", errors="ignore")
    except OSError:
      continue
    match = pattern.search(text)
    if not match:
      continue
    start = max(0, match.start() - 100)
    end = min(len(text), match.end() + 140)
    snippet = _HTML_TAG_RE.sub(" ", text[start:end])
    snippet = " ".join(snippet.split())
    results.append({
        "file": str(fp),
        "line": text.count("\n", 0, match.start()) + 1,
        "snippet": snippet,
    })
  return results


def discover_all(
    *,
    vendors: Sequence[str] = VENDORS,
    explicit_install_dir: str = "",
    extra_doc_dirs: Sequence[str] = (),
    search_query: str = "",
    max_matches: int = 20,
    env: Mapping[str, str] | None = None,
    extra_search_bases: Sequence[pathlib.Path] | None = None,
    is_windows: bool | None = None,
) -> dict[str, Any]:
  """Builds an advisory dynamic vendor-doc discovery report.

  Args:
    vendors: Vendor keys to inspect (defaults to all supported EM vendors).
    explicit_install_dir: Optional caller-supplied install root (single vendor).
    extra_doc_dirs: Optional arbitrary local directories or files to search.
    search_query: Optional case-insensitive substring to search in local docs.
    max_matches: Maximum local search matches per vendor/custom dir.
    env: Optional environment mapping override (defaults to `os.environ`).
    extra_search_bases: Optional search root override for tests.
    is_windows: Optional Windows platform flag override for tests.

  Returns:
    JSON-serializable discovery payload with install roots, local doc paths,
    live introspection commands, and optional online portals.
  """
  report: dict[str, Any] = {
      "platform": sys.platform,
      "advisory_note": (
          "Optional helper only — never a hard requirement. If local paths or"
          " online portals differ on this host, pass --install-dir /"
          " --search-dir or use live runtime introspection directly."
      ),
      "vendors": {},
  }
  warnings: list[str] = []
  if explicit_install_dir.strip() and len(vendors) != 1:
    warnings.append(
        f"Ignored explicit_install_dir ({explicit_install_dir.strip()!r})"
        f" because {len(vendors)} vendors were requested; specify a single"
        " vendor to apply an explicit install directory."
    )
  if warnings:
    report["warnings"] = warnings
  resolved_extra_dirs: list[str] = []
  for raw_dir in extra_doc_dirs:
    cleaned = raw_dir.strip()
    if not cleaned:
      continue
    p = pathlib.Path(cleaned).expanduser()
    try:
      if p.exists():
        resolved_extra_dirs.append(str(p.resolve()))
    except OSError:
      continue

  for vendor in vendors:
    spec = VENDOR_SPECS[vendor]
    eff_install_dir = explicit_install_dir if len(vendors) == 1 else ""
    roots = discover_vendor_install_roots(
        vendor,
        explicit_install_dir=eff_install_dir,
        env=env,
        extra_search_bases=extra_search_bases,
        is_windows=is_windows,
    )
    docs = discover_local_doc_paths(vendor, roots)
    notes: list[str] = []
    # If the caller explicitly pointed to a non-standard install directory and
    # preset subpaths didn't match, include that directory directly so search
    # still works without brittle layout assumptions.
    if eff_install_dir.strip() and not docs and roots:
      docs = [roots[0]]
      notes.append(
          "No standard doc subfolder matched under --install-dir; falling back"
          " to the provided directory directly."
      )
    entry: dict[str, Any] = {
        "display_name": spec.display_name,
        "discovered_install_roots": roots,
        "local_doc_paths": docs,
        "live_introspection_commands": list(spec.live_introspection),
        "online_doc_portals": list(spec.online_portals),
    }
    if notes:
      entry["notes"] = notes
    if search_query.strip():
      entry["local_search_matches"] = search_local_docs(
          docs, search_query, max_matches=max_matches
      )
    report["vendors"][vendor] = entry

  if resolved_extra_dirs:
    custom_entry: dict[str, Any] = {"search_dirs": resolved_extra_dirs}
    if search_query.strip():
      custom_entry["local_search_matches"] = search_local_docs(
          resolved_extra_dirs, search_query, max_matches=max_matches
      )
    report["custom_search_dirs"] = custom_entry
  return report


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entry point for dynamic vendor documentation discovery."""
  parser = argparse.ArgumentParser(
      description=(
          "Dynamically discover local EDA vendor installs and documentation"
          " paths on this machine."
      )
  )
  parser.add_argument(
      "--vendor",
      choices=("all",) + VENDORS,
      default="all",
      help="Vendor to inspect (default: all).",
  )
  parser.add_argument(
      "--install-dir",
      default="",
      help="Optional explicit installation root override (single vendor).",
  )
  parser.add_argument(
      "--search-dir",
      action="append",
      default=[],
      help=(
          "Optional arbitrary local directory or file to search directly"
          " (repeatable)."
      ),
  )
  parser.add_argument(
      "--search",
      default="",
      help="Optional keyword to search inside locally discovered doc files.",
  )
  parser.add_argument(
      "--max-matches",
      type=int,
      default=20,
      help="Maximum local search matches per vendor (default: 20).",
  )
  args = parser.parse_args(argv)
  if args.install_dir.strip() and args.vendor == "all":
    parser.error("--install-dir requires a specific --vendor (not 'all').")
  selected = VENDORS if args.vendor == "all" else (args.vendor,)
  payload = discover_all(
      vendors=selected,
      explicit_install_dir=args.install_dir,
      extra_doc_dirs=args.search_dir,
      search_query=args.search,
      max_matches=args.max_matches,
  )
  print(json.dumps(payload, indent=2))
  return 0


if __name__ == "__main__":
  sys.exit(main())
