"""Read-only per-engine local CAD/EDA API extractors and vendor sample indexers.

Extracts locally installed API symbols, signatures, enums, and vendor sample
idioms without launching interactive CAD sessions or invoking side-effecting
properties:
  - Build123d / CadQuery: Python `inspect.getattr_static` + `inspect.signature`
    and AST scan of installed site-packages and example scripts.
  - SolidWorks / Creo: Read-only COM `ITypeLib` / `ITypeInfo` traversal
    (`GetFuncDesc` / `GetVarDesc` / `GetNames`, zero `makepy` writes) plus
    vendor `.vb` / `.cs` / `.py` sample scan.
  - Siemens NXOpen: Read-only `.pyi` / `.py` AST walker over `NXBIN/python`
    stubs and `SampleNXOpenApplications/Python`.
  - Cadence Allegro: Plain-text parser for `DOC/FUNCS/*.txt`, SKILL `.il`
    sample scan, and `listFunctions` fallback.

Pure Python stdlib with zero corporate-internal substrings so this module ships
cleanly in offline and external distributions.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Mapping, Sequence
import contextlib
import dataclasses
import os
import pathlib
import re
import time
import types
from typing import Any

MAX_SAMPLE_FILES = 200
MAX_ALLEGRO_SAMPLE_FILES = 300
MAX_SAMPLE_FILE_BYTES = 65536
MAX_STUB_FILE_BYTES = 32 * 1024 * 1024
MAX_EXTRACTED_SYMBOLS = 20000
MAX_NX_STUB_FILES = 500
MAX_NX_EXTRACTED_SYMBOLS = 60000
MAX_NX_SECONDARY_SUBMODULE_SYMBOLS = 4000
MAX_DOC_SNIPPET_CHARS = 160
MAX_SIGNATURE_CHARS = 160
DEFAULT_WALK_DEADLINE_S = 5.0
DEFAULT_STUB_PARSE_DEADLINE_S = 15.0
DEFAULT_NX_EXTRACT_BUDGET_S = 18.0
_LARGE_STUB_BYTES_THRESHOLD = 2 * 1024 * 1024
_LARGE_STUB_AST_MAX_BYTES = 8 * 1024 * 1024

# Core NXOpen namespaces prioritized ahead of alphabetical AEC/BlockStyler/CAE/
# CAM so Features and UF stubs are never starved by extraction budgets.
_NX_PRIORITY_SUBMODULES: types.MappingProxyType[str, int] = (
    types.MappingProxyType({
        "__init__": 0,
        "features": 1,
        "uf": 2,
        "assemblies": 3,
        "geometricutilities": 4,
        "geometricanalysis": 5,
        "annotations": 6,
        "drawings": 7,
        "drafting": 8,
        "motion": 9,
        "sheetmetal": 10,
        "display": 11,
        "gateway": 12,
        "preferences": 13,
        "pdm": 14,
        "positioning": 15,
        "layer": 16,
        "measure": 17,
        "facet": 18,
    })
)

_COM_BASE_METHODS: frozenset[str] = frozenset({
    "QueryInterface",
    "AddRef",
    "Release",
    "GetTypeInfoCount",
    "GetTypeInfo",
    "GetIDsOfNames",
    "Invoke",
})
_INVOKE_PROPERTYGET = 2
_INVOKE_PROPERTYPUT = 4
_INVOKE_PROPERTYPUTREF = 8

_SKILL_DEFUN_RE = re.compile(
    r"^\s*\(\s*(?:defun|procedure)\s+([A-Za-z_][A-Za-z0-9_?]*)\s*\(([^)]*)\)",
    re.MULTILINE,
)
_SKILL_AXL_CALL_RE = re.compile(r"(?:\(\s*|\b)(axl[A-Za-z0-9_]+)(?=\s|\()")
_SW_CALL_RE = re.compile(
    r"\b((?:swApp|swModel|ModelDoc2|Extension|FeatureManager|SketchManager|"
    r"Part|AssemblyDoc|DrawingDoc)(?:\.[A-Za-z_][A-Za-z0-9_]*){1,3})\s*\("
)
_CREO_CALL_RE = re.compile(
    r"\b((?:Ipfc|CCpfc|CMpfc|Epfc|pfc|Mpfc)[A-Za-z0-9_]+"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*){0,2})\b"
)
# Case-insensitive SPB 24.1 DOC/FUNCS section headers anchored with ':' or EOL
# so prose lines like "Returns t if..." never hijack sections.
_ALLEGRO_SECTION_RE = re.compile(
    r"^\s*(NAME|FUNCTION|SYNTAX|SYNOPSIS|USAGE|DESCRIPTION|NEEDS|PARAMETERS|"
    r"ARGUMENTS|RETURNS?|RETURN\s+VALUE|EXAMPLES?|SEE\s+ALSO|NOTES?|WARNINGS?)"
    r"\s*(?::\s*(.*))?$",
    re.IGNORECASE,
)
_ALLEGRO_SECTION_ALIASES: types.MappingProxyType[str, str] = (
    types.MappingProxyType({
        "FUNCTION": "NAME",
        "SYNOPSIS": "SYNTAX",
        "USAGE": "SYNTAX",
        "RETURN": "RETURNS",
        "RETURN VALUE": "RETURNS",
        "EXAMPLES": "EXAMPLE",
    })
)
_ALLEGRO_UNDERLINE_RE = re.compile(r"^\s*[-=_~*]{3,}\s*$")
_ALLEGRO_SKILL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_?]*")
_ALLEGRO_NAME_LINE_RE = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_?]*)(?:\s*-\s*(.+))?$"
)
_STUB_CLASS_DEF_RE = re.compile(
    r"^([ \t]*)(?:async\s+)?(class|def)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?=[(\[:])"
)


@dataclasses.dataclass(frozen=True)
class ExtractedSymbol:
  """One locally extracted API symbol or vendor sample reference.

  Attributes:
    symbol: Fully qualified symbol or sample identifier.
    parent: Enclosing class, interface, module, or sample group.
    kind: Symbol category (`method`, `func`, `enum`, `class`, `property`, or
      `sample`).
    signature: Concise parameter/return signature text.
    doc_snippet: Brief one-line doc or usage summary.
    source_path: Relative source or vendor sample reference path.
    is_sample: Whether this entry comes from a vendor sample script.
  """

  symbol: str
  parent: str = ""
  kind: str = "method"
  signature: str = ""
  doc_snippet: str = ""
  source_path: str = ""
  is_sample: bool = False


@dataclasses.dataclass(frozen=True)
class ExtractionResult:
  """Bundled output from a local per-suite API extraction run.

  Attributes:
    suite: Canonical suite name (`creo`, `solidworks`, `nx`, `allegro`,
      `build123d`, or `cadquery`).
    version: Detected local version string (may be empty if unknown).
    records: Extracted symbol and vendor sample records.
    binary_paths: Primary binary or typelib paths for fingerprint invalidation.
    package_versions: Python package version map for fingerprint invalidation.
  """

  suite: str
  version: str = ""
  records: tuple[ExtractedSymbol, ...] = ()
  binary_paths: tuple[str, ...] = ()
  package_versions: Mapping[str, str] = dataclasses.field(
      default_factory=lambda: types.MappingProxyType({})
  )


def _truncate(text: str, max_chars: int) -> str:
  cleaned = " ".join((text or "").split())
  if len(cleaned) <= max_chars:
    return cleaned
  if max_chars <= 3:
    return cleaned[:max_chars]
  return cleaned[: max_chars - 3] + "..."


def _read_bounded_text(
    path: pathlib.Path, max_bytes: int = MAX_SAMPLE_FILE_BYTES
) -> str:
  """Reads up to `max_bytes` decoding UTF-8-SIG (stripping BOM) with fallback."""
  try:
    with path.open("rb") as f:
      raw = f.read(max_bytes)
  except OSError:
    return ""
  if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
    return raw.decode("utf-16", errors="replace").lstrip("\ufeff")
  try:
    return raw.decode("utf-8-sig")
  except UnicodeDecodeError:
    return raw.decode("cp1252", errors="replace").lstrip("\ufeff")


def _nx_entry_priority_key(entry_name: str) -> tuple[int, str]:
  """Sorts core NXOpen namespaces ahead of alphabetical AEC/CAE/CAM."""
  low = entry_name.lower()
  return (_NX_PRIORITY_SUBMODULES.get(low, 999), low)


def _iter_bounded_files(
    roots: Sequence[str | os.PathLike[str]],
    suffixes: frozenset[str],
    max_files: int = MAX_SAMPLE_FILES,
    *,
    deadline_s: float = DEFAULT_WALK_DEADLINE_S,
    deadline: float | None = None,
    entry_priority_key: Callable[[str], tuple[int, str]] | None = None,
) -> list[tuple[pathlib.Path, pathlib.Path]]:
  """Collects up to `max_files` matching files within a wall-clock budget."""
  collected: list[tuple[pathlib.Path, pathlib.Path]] = []
  walk_deadline = time.monotonic() + max(0.1, float(deadline_s))
  if deadline is not None:
    walk_deadline = min(walk_deadline, deadline)
  for raw_root in roots:
    if time.monotonic() >= walk_deadline:
      break
    root = pathlib.Path(raw_root)
    if not root.is_dir():
      continue
    try:
      for dirpath, dirnames, filenames in os.walk(root):
        if time.monotonic() >= walk_deadline:
          return collected
        dirnames[:] = [
            d for d in dirnames if not d.startswith(".") and d != "__pycache__"
        ]
        if entry_priority_key is not None:
          dirnames.sort(key=entry_priority_key)
          ordered_files = sorted(
              filenames,
              key=lambda fname: entry_priority_key(pathlib.Path(fname).stem),
          )
        else:
          dirnames.sort()
          ordered_files = sorted(filenames)
        for fname in ordered_files:
          fpath = pathlib.Path(dirpath) / fname
          if fpath.suffix.lower() not in suffixes:
            continue
          collected.append((root, fpath))
          if len(collected) >= max_files:
            return collected
    except OSError:
      continue
  return collected


# ---------------------------------------------------------------------------
# 1. Build123d / CadQuery (AST sample/package walk)
# ---------------------------------------------------------------------------


def index_python_vendor_samples(
    sample_dirs: Sequence[str | os.PathLike[str]],
    *,
    suite: str = "build123d",
    max_files: int = MAX_SAMPLE_FILES,
    deadline: float | None = None,
) -> list[ExtractedSymbol]:
  """AST-indexes Python CAD sample scripts (Build123d / CadQuery / NXOpen).

  Args:
    sample_dirs: Directories containing `.py` vendor sample scripts.
    suite: Target suite label used for grouping sample symbols.
    max_files: Maximum number of `.py` files to scan.
    deadline: Optional monotonic timestamp bounding walk and parse time.

  Returns:
    List of `ExtractedSymbol` records with `is_sample=True`.
  """
  if deadline is not None and time.monotonic() >= deadline:
    return []
  records: list[ExtractedSymbol] = []
  files = _iter_bounded_files(
      sample_dirs, frozenset({".py"}), max_files, deadline=deadline
  )
  for root, fpath in files:
    if deadline is not None and time.monotonic() >= deadline:
      break
    source = _read_bounded_text(fpath)
    if not source.strip():
      continue
    try:
      tree = ast.parse(source)
    except SyntaxError:
      continue
    rel = fpath.relative_to(root).as_posix()
    for node in ast.walk(tree):
      if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
        args_str = ", ".join(a.arg for a in node.args.args[:8])
        doc = ast.get_docstring(node) or ""
        first_line = doc.splitlines()[0].strip() if doc.strip() else ""
        records.append(
            ExtractedSymbol(
                symbol=f"{suite}.sample.{fpath.stem}.{node.name}",
                parent=f"{suite}.sample",
                kind="sample",
                signature=f"({args_str})",
                doc_snippet=_truncate(first_line, MAX_DOC_SNIPPET_CHARS),
                source_path=f"{rel}:{node.lineno}",
                is_sample=True,
            )
        )
      elif isinstance(node, ast.Call):
        dotted = _ast_dotted_name(node.func)
        if not dotted:
          continue
        if (
            suite == "nx"
            and (
                "NXOpen" in dotted
                or "Create" in dotted
                or dotted.endswith(".Commit")
            )
        ) or (
            suite in ("build123d", "cadquery")
            and any(
                tok in dotted
                for tok in (
                    "export_step",
                    "exporters.export",
                    "BuildPart",
                    "BuildSketch",
                    "Workplane",
                    "extrude",
                    "fillet",
                    "chamfer",
                )
            )
        ):
          records.append(
              ExtractedSymbol(
                  symbol=f"{suite}.sample.{dotted}",
                  parent=f"{suite}.sample",
                  kind="sample",
                  signature=f"{dotted}(...)",
                  doc_snippet=f"Sample call in {rel}:{node.lineno}",
                  source_path=f"{rel}:{node.lineno}",
                  is_sample=True,
              )
          )
    if len(records) >= MAX_EXTRACTED_SYMBOLS:
      break
  return records[:MAX_EXTRACTED_SYMBOLS]


def _ast_dotted_name(node: ast.AST) -> str:
  parts: list[str] = []
  cur: ast.AST | None = node
  while isinstance(cur, ast.Attribute):
    parts.append(cur.attr)
    cur = cur.value
  if isinstance(cur, ast.Name):
    parts.append(cur.id)
    parts.reverse()
    return ".".join(parts)
  return ""


def _discover_python_venv_site_packages() -> list[pathlib.Path]:
  """Finds isolated CAD Python venv site-packages directories read-only."""
  candidates: list[pathlib.Path] = []
  seen: set[pathlib.Path] = set()
  venv_roots: list[pathlib.Path] = []
  for env_key in ("GEMCAD_CAD_VENV", "GEMCAD_OS_VENV", "GEMCAD_OCCT_VENV"):
    val = os.environ.get(env_key, "").strip()
    if val:
      venv_roots.append(pathlib.Path(val))
  for data_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    val = os.environ.get(data_key, "").strip()
    if val:
      venv_roots.append(pathlib.Path(val) / "venv")
  if os.name == "nt":
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
      venv_roots.append(pathlib.Path(local_app) / "gemcad" / "venv")
  else:
    venv_roots.append(pathlib.Path.home() / ".gemini" / "gemcad_cad_venv")
    xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_base = (
        pathlib.Path(xdg_cache) if xdg_cache else pathlib.Path.home() / ".cache"
    )
    venv_roots.append(cache_base / "gemcad" / "venv")
    venv_roots.append(pathlib.Path("/opt/cad-venv"))

  for venv in venv_roots:
    if not venv.is_dir():
      continue
    win_sp = venv / "Lib" / "site-packages"
    if win_sp.is_dir() and win_sp not in seen:
      seen.add(win_sp)
      candidates.append(win_sp)
    lib_dir = venv / "lib"
    if lib_dir.is_dir():
      with contextlib.suppress(OSError):
        for py_dir in sorted(lib_dir.glob("python*")):
          sp = py_dir / "site-packages"
          if sp.is_dir() and sp not in seen:
            seen.add(sp)
            candidates.append(sp)
  return candidates


def _read_dist_info_version(site_packages: pathlib.Path, pkg_name: str) -> str:
  """Reads `Version:` from `<pkg>-*.dist-info/METADATA` without importing."""
  try:
    for meta in sorted(site_packages.glob(f"{pkg_name}-*.dist-info/METADATA")):
      text = _read_bounded_text(meta, max_bytes=4096)
      for line in text.splitlines():
        if line.startswith("Version:"):
          return line.split(":", 1)[1].strip()[:48]
  except OSError:
    pass
  return ""


# ---------------------------------------------------------------------------
# 2. SolidWorks & Creo (Read-Only COM ITypeLib / ITypeInfo + VB/CS Samples)
# ---------------------------------------------------------------------------


def extract_from_typelib_object(
    typelib: Any,
    *,
    source_label: str = "",
    max_symbols: int = MAX_EXTRACTED_SYMBOLS,
) -> list[ExtractedSymbol]:
  """Walks a COM `ITypeLib` object read-only without `makepy` or COM launch.

  Filters `IUnknown`/`IDispatch` boilerplate methods, inspects `fdesc.invkind`
  for property classification, and trims trailing `[out, retval]` parameters.

  Args:
    typelib: COM `ITypeLib` instance returned by `pythoncom.LoadTypeLib` (or a
      compatible test double).
    source_label: Short typelib filename label (e.g. `"sldworks.tlb"`).
    max_symbols: Maximum symbols to extract.

  Returns:
    List of extracted `ExtractedSymbol` records.
  """
  records: list[ExtractedSymbol] = []
  seen: set[str] = set()
  try:
    count = int(typelib.GetTypeInfoCount())
  except Exception:  # pylint: disable=broad-exception-caught
    return records

  for idx in range(max(0, count)):
    if len(records) >= max_symbols:
      break
    try:
      type_info = typelib.GetTypeInfo(idx)
      doc_tuple = type_info.GetDocumentation(-1)
      type_name = str(doc_tuple[0] or "").strip() if doc_tuple else ""
      type_doc = (
          str(doc_tuple[1] or "").strip()
          if doc_tuple and len(doc_tuple) > 1
          else ""
      )
      if not type_name or type_name.startswith("_"):
        continue
      type_attr = type_info.GetTypeAttr()
      c_funcs = int(getattr(type_attr, "cFuncs", 0) or 0)
      c_vars = int(getattr(type_attr, "cVars", 0) or 0)
    except Exception:  # pylint: disable=broad-exception-caught
      continue

    if type_name not in seen:
      seen.add(type_name)
      records.append(
          ExtractedSymbol(
              symbol=type_name,
              parent=source_label,
              kind="class",
              doc_snippet=_truncate(type_doc, MAX_DOC_SNIPPET_CHARS),
              source_path=source_label,
          )
      )

    for func_idx in range(max(0, c_funcs)):
      if len(records) >= max_symbols:
        break
      try:
        fdesc = type_info.GetFuncDesc(func_idx)
        memid = getattr(fdesc, "memid", None)
        if memid is None:
          continue
        invkind = int(getattr(fdesc, "invkind", 1) or 1)
        names = type_info.GetNames(memid)
        if not names:
          continue
        func_name = str(names[0] or "").strip()
        if (
            not func_name
            or func_name.startswith("_")
            or func_name in _COM_BASE_METHODS
        ):
          continue
        full_sym = f"{type_name}.{func_name}"
        if full_sym in seen:
          continue
        if invkind in (_INVOKE_PROPERTYPUT, _INVOKE_PROPERTYPUTREF):
          # Record property setter only if getter isn't already recorded, with
          # kind="property" rather than a misleading `(RHS)` method.
          seen.add(full_sym)
          records.append(
              ExtractedSymbol(
                  symbol=full_sym,
                  parent=type_name,
                  kind="property",
                  signature="",
                  source_path=source_label,
              )
          )
          continue
        param_names = [str(n) for n in names[1:] if n]
        args_meta = getattr(fdesc, "args", None)
        if isinstance(args_meta, Sequence) and len(args_meta) == len(
            param_names
        ):
          # Drop trailing `[out, retval]` parameter (flag bit 0x08).
          filtered_params: list[str] = []
          for pname, pmeta in zip(param_names, args_meta, strict=True):
            pflags = (
                int(pmeta[1])
                if isinstance(pmeta, (tuple, list)) and len(pmeta) > 1
                else 0
            )
            if pflags & 0x08:
              continue
            filtered_params.append(pname)
          param_names = filtered_params
        kind = "property" if invkind == _INVOKE_PROPERTYGET else "method"
        sig = (
            ""
            if kind == "property" and not param_names
            else _truncate(f"({', '.join(param_names)})", MAX_SIGNATURE_CHARS)
        )
        seen.add(full_sym)
        records.append(
            ExtractedSymbol(
                symbol=full_sym,
                parent=type_name,
                kind=kind,
                signature=sig,
                source_path=source_label,
            )
        )
      except Exception:  # pylint: disable=broad-exception-caught
        continue

    for var_idx in range(max(0, c_vars)):
      if len(records) >= max_symbols:
        break
      try:
        vdesc = type_info.GetVarDesc(var_idx)
        memid = getattr(vdesc, "memid", None)
        if memid is None:
          continue
        names = type_info.GetNames(memid)
        if not names:
          continue
        var_name = str(names[0] or "").strip()
        if not var_name or var_name.startswith("_"):
          continue
        val = getattr(vdesc, "value", None)
        full_sym = f"{type_name}.{var_name}"
        if full_sym in seen:
          continue
        seen.add(full_sym)
        records.append(
            ExtractedSymbol(
                symbol=full_sym,
                parent=type_name,
                kind="enum",
                signature=f"= {val}" if val is not None else "",
                source_path=source_label,
            )
        )
      except Exception:  # pylint: disable=broad-exception-caught
        continue

  return records


def extract_typelib_symbols(
    tlb_paths: Sequence[str | os.PathLike[str]],
    *,
    load_typelib: Callable[[str], Any] | None = None,
    max_symbols: int = MAX_EXTRACTED_SYMBOLS,
) -> list[ExtractedSymbol]:
  """Loads one or more COM TypeLibs read-only and extracts their symbols.

  Allocates a fair per-typelib symbol budget so a large primary typelib does
  not starve companion enum/simulation typelibs, and initializes COM on worker
  threads when using `pythoncom`.

  Args:
    tlb_paths: Paths to `.tlb`, `.dll`, or `.exe` files with embedded typelibs.
    load_typelib: Optional callable replacing `pythoncom.LoadTypeLib` for tests.
    max_symbols: Maximum total symbols across all typelibs.

  Returns:
    List of extracted `ExtractedSymbol` records (empty if `pythoncom` is
    unavailable and no `load_typelib` override is provided).
  """
  if not tlb_paths:
    return []
  loader = load_typelib
  pycom: Any = None
  com_initialized = False
  if loader is None:
    try:
      import pythoncom  # pylint: disable=g-import-not-at-top  # type: ignore[import-not-found]

      pycom = pythoncom
      loader = pythoncom.LoadTypeLib
      with contextlib.suppress(Exception):
        pycom.CoInitialize()
        com_initialized = True
    except ImportError:
      return []

  records: list[ExtractedSymbol] = []
  per_tlb_cap = max(1000, max_symbols // max(1, len(tlb_paths)))
  try:
    for raw_path in tlb_paths:
      if len(records) >= max_symbols:
        break
      path = pathlib.Path(raw_path)
      if load_typelib is None and not path.is_file():
        continue
      try:
        tlb = loader(str(path))
      except Exception:  # pylint: disable=broad-exception-caught
        continue
      budget = min(per_tlb_cap, max_symbols - len(records))
      records.extend(
          extract_from_typelib_object(
              tlb, source_label=path.name, max_symbols=budget
          )
      )
  finally:
    if com_initialized and pycom is not None:
      with contextlib.suppress(Exception):
        pycom.CoUninitialize()
  return records


def index_com_vendor_samples(
    sample_dirs: Sequence[str | os.PathLike[str]],
    *,
    suite: str,
    max_files: int = MAX_SAMPLE_FILES,
) -> list[ExtractedSymbol]:
  """Indexes SolidWorks or Creo text vendor sample scripts (`.vb`, `.cs`, `.py`).

  Args:
    sample_dirs: Vendor sample directories on disk.
    suite: `"solidworks"` or `"creo"`.
    max_files: Maximum number of sample files to scan.

  Returns:
    List of `ExtractedSymbol` records with `is_sample=True`.
  """
  pattern = _SW_CALL_RE if suite == "solidworks" else _CREO_CALL_RE
  suffixes = frozenset({".vb", ".cls", ".bas", ".cs", ".py", ".txt"})
  files = _iter_bounded_files(sample_dirs, suffixes, max_files)
  records: list[ExtractedSymbol] = []
  seen: set[tuple[str, str]] = set()

  for root, fpath in files:
    text = _read_bounded_text(fpath)
    if not text:
      continue
    rel = fpath.relative_to(root).as_posix()
    for lineno, line in enumerate(text.splitlines(), start=1):
      for match in pattern.finditer(line):
        sym = match.group(1)
        key = (sym, rel)
        if key in seen:
          continue
        seen.add(key)
        records.append(
            ExtractedSymbol(
                symbol=f"{suite}.sample.{sym}",
                parent=f"{suite}.sample",
                kind="sample",
                signature=_truncate(line.strip(), MAX_SIGNATURE_CHARS),
                doc_snippet=f"Vendor sample in {rel}:{lineno}",
                source_path=f"{rel}:{lineno}",
                is_sample=True,
            )
        )
        if len(records) >= MAX_EXTRACTED_SYMBOLS:
          return records
  return records


# ---------------------------------------------------------------------------
# 3. Siemens NXOpen & Python Package AST Stub Walker
# ---------------------------------------------------------------------------


def _walk_stub_body(
    body: Sequence[ast.stmt],
    parent_qual: str,
    src_path: str,
    records: list[ExtractedSymbol],
    seen: set[str],
    max_symbols: int,
    *,
    in_class: bool = False,
    is_init: bool = False,
    root_pkg: str = "",
    submodule_aliases: list[tuple[str, str]] | None = None,
) -> None:
  """Recursively extracts classes, methods, annotated attrs, enums, re-exports."""
  for node in body:
    if len(records) >= max_symbols:
      return
    if isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
      qual = f"{parent_qual}.{node.name}" if parent_qual else node.name
      if qual not in seen:
        seen.add(qual)
        doc = ast.get_docstring(node) or ""
        first = doc.splitlines()[0].strip() if doc.strip() else ""
        records.append(
            ExtractedSymbol(
                symbol=qual,
                parent=parent_qual,
                kind="class",
                doc_snippet=_truncate(first, MAX_DOC_SNIPPET_CHARS),
                source_path=f"{src_path}:{node.lineno}",
            )
        )
      _walk_stub_body(
          node.body,
          qual,
          src_path,
          records,
          seen,
          max_symbols,
          in_class=True,
      )
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
      if node.name.startswith("_"):
        continue
      qual = f"{parent_qual}.{node.name}" if parent_qual else node.name
      if qual in seen:
        continue
      seen.add(qual)
      arg_names = [a.arg for a in node.args.args if a.arg != "self"]
      doc = ast.get_docstring(node) or ""
      first = doc.splitlines()[0].strip() if doc.strip() else ""
      records.append(
          ExtractedSymbol(
              symbol=qual,
              parent=parent_qual,
              kind="method" if in_class else "func",
              signature=_truncate(
                  f"({', '.join(arg_names)})", MAX_SIGNATURE_CHARS
              ),
              doc_snippet=_truncate(first, MAX_DOC_SNIPPET_CHARS),
              source_path=f"{src_path}:{node.lineno}",
          )
      )
    elif isinstance(node, ast.Assign):
      for target in node.targets:
        if isinstance(target, ast.Name) and not target.id.startswith("_"):
          qual = f"{parent_qual}.{target.id}" if parent_qual else target.id
          if qual in seen:
            continue
          seen.add(qual)
          records.append(
              ExtractedSymbol(
                  symbol=qual,
                  parent=parent_qual,
                  kind="enum",
                  source_path=f"{src_path}:{node.lineno}",
              )
          )
    elif isinstance(node, ast.AnnAssign):
      if isinstance(node.target, ast.Name) and not node.target.id.startswith(
          "_"
      ):
        qual = (
            f"{parent_qual}.{node.target.id}" if parent_qual else node.target.id
        )
        if qual in seen:
          continue
        seen.add(qual)
        records.append(
            ExtractedSymbol(
                symbol=qual,
                parent=parent_qual,
                kind="property" if in_class else "enum",
                source_path=f"{src_path}:{node.lineno}",
            )
        )
    elif is_init and isinstance(node, ast.ImportFrom):
      mod_str = node.module or ""
      is_internal = node.level > 0 or (
          root_pkg
          and (mod_str == root_pkg or mod_str.startswith(f"{root_pkg}."))
      )
      if not is_internal:
        continue
      src_base = (
          f"{parent_qual}.{mod_str}"
          if (node.level > 0 and mod_str and parent_qual)
          else (parent_qual if node.level > 0 else mod_str)
      )
      for alias in node.names:
        if alias.name == "*":
          continue
        exported = alias.asname or alias.name
        if not exported or exported.startswith("_"):
          continue
        qual = f"{parent_qual}.{exported}" if parent_qual else exported
        if qual not in seen:
          seen.add(qual)
          records.append(
              ExtractedSymbol(
                  symbol=qual,
                  parent=parent_qual,
                  kind="func",
                  source_path=f"{src_path}:{node.lineno}",
              )
          )
        if submodule_aliases is not None and src_base:
          src_qual = f"{src_base}.{alias.name}"
          if src_qual != qual:
            submodule_aliases.append((src_qual, qual))


def _has_stub_definitions(tree: ast.Module) -> bool:
  """Returns True if `tree` contains at least one class or function node."""
  return any(
      isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
      for node in tree.body
  )


def _step_back_over_decorators(lines: Sequence[str], cut: int) -> int:
  """Steps `cut` backwards over preceding `@decorator` lines at same indent."""
  if cut <= 0 or cut >= len(lines):
    return cut
  target_indent = len(lines[cut]) - len(lines[cut].lstrip(" \t"))
  cur = cut
  while cur > 0:
    prev = lines[cur - 1]
    prev_stripped = prev.lstrip(" \t")
    if not prev_stripped:
      # Only skip blank lines if a decorator sits immediately above.
      look = cur - 2
      while look >= 0 and not lines[look].strip():
        look -= 1
      if look >= 0 and lines[look].lstrip(" \t").startswith("@"):
        cur -= 1
        continue
      break
    prev_indent = len(prev) - len(prev_stripped)
    if prev_stripped.startswith("@") and prev_indent == target_indent:
      cur -= 1
      continue
    break
  return cur


def _parse_stub_source_with_trim(
    source: str,
    *,
    deadline: float | None = None,
) -> ast.Module | None:
  """Parses stub `source`, trimming cleanly at def/class boundary if truncated."""
  if deadline is not None and time.monotonic() >= deadline:
    return None
  try:
    return ast.parse(source)
  except SyntaxError as exc:
    lines = source.splitlines()
    if len(lines) <= 1:
      return None
    err_idx = min(max(1, exc.lineno or len(lines)), len(lines))
    # Cap retries tightly for multi-MB stubs so repeated full-prefix ast.parse
    # calls cannot exhaust the remote extraction wall-clock budget.
    max_attempts = 3 if len(source) >= _LARGE_STUB_BYTES_THRESHOLD else 8
    # Scan backwards from the truncation point trying the closest def/class
    # boundary first (nested methods before enclosing classes), stepping over
    # preceding `@decorator` lines, and rejecting imports-only empty prefixes.
    attempts = 0
    seen_cuts: set[int] = set()
    for raw_cut in range(err_idx - 1, 0, -1):
      if deadline is not None and time.monotonic() >= deadline:
        return None
      stripped = lines[raw_cut].lstrip(" \t")
      if not stripped.startswith(("def ", "async def ", "class ")):
        continue
      cut = _step_back_over_decorators(lines, raw_cut)
      if cut <= 0 or cut in seen_cuts:
        continue
      seen_cuts.add(cut)
      attempts += 1
      try:
        parsed = ast.parse("\n".join(lines[:cut]))
      except SyntaxError:
        if attempts >= max_attempts:
          break
        continue
      if _has_stub_definitions(parsed):
        return parsed
      if attempts >= max_attempts:
        break
    return None


_MAX_DEF_CONTINUATION_LINES = 20


def _collect_def_signature_text(
    lines: Sequence[str],
    line_idx: int,
    start_idx: int,
    max_continuation_lines: int = _MAX_DEF_CONTINUATION_LINES,
) -> str:
  """Collects a single- or multi-line `def` parameter header until balanced."""
  max_end = min(len(lines), line_idx + 1 + max_continuation_lines)
  collected: list[str] = []
  seen_open_paren = False
  paren_depth = 0
  bracket_depth = 0
  in_generic = False

  for cur_idx in range(line_idx, max_end):
    raw = lines[cur_idx]
    if cur_idx > line_idx and _STUB_CLASS_DEF_RE.match(raw):
      break
    scan_start = start_idx if cur_idx == line_idx else 0
    in_quote: str | None = None
    escape = False
    code_end = len(raw)
    i = scan_start
    while i < len(raw):
      ch = raw[i]
      if in_quote is not None:
        if escape:
          escape = False
        elif ch == "\\":
          escape = True
        elif ch == in_quote:
          in_quote = None
        i += 1
        continue
      if ch == "#":
        code_end = i
        break
      if ch in ("'", '"'):
        in_quote = ch
        i += 1
        continue
      if not seen_open_paren:
        if ch == "[":
          in_generic = True
          bracket_depth += 1
        elif ch == "]" and in_generic:
          bracket_depth = max(0, bracket_depth - 1)
          if bracket_depth == 0:
            in_generic = False
        elif ch == "(" and not in_generic:
          seen_open_paren = True
          paren_depth = 1
      else:
        if ch == "(":
          paren_depth += 1
        elif ch == ")":
          paren_depth -= 1
          if paren_depth == 0:
            code_end = i + 1
            break
      i += 1

    collected.append(raw[:code_end])
    if seen_open_paren and paren_depth == 0:
      break
    if not seen_open_paren and not in_generic:
      break

  return "\n".join(collected)


def _extract_balanced_def_params(line: str, start_idx: int) -> list[str]:
  """Extracts parameter names from a `def` header using balanced nesting."""
  n = len(line)
  idx = start_idx
  while idx < n and line[idx] in " \t\r\n":
    idx += 1
  if idx < n and line[idx] == "[":
    depth = 0
    in_quote: str | None = None
    escape = False
    while idx < n:
      ch = line[idx]
      idx += 1
      if in_quote is not None:
        if escape:
          escape = False
        elif ch == "\\":
          escape = True
        elif ch == in_quote:
          in_quote = None
        continue
      if ch in ("'", '"'):
        in_quote = ch
      elif ch == "[":
        depth += 1
      elif ch == "]":
        depth -= 1
        if depth == 0:
          break
    while idx < n and line[idx] in " \t\r\n":
      idx += 1
  if idx >= n or line[idx] != "(":
    return []
  paren_depth = 1
  bracket_depth = 0
  brace_depth = 0
  in_quote = None
  escape = False
  in_comment = False
  parts: list[str] = []
  buf: list[str] = []
  for ch in line[idx + 1 :]:
    if in_comment:
      if ch == "\n":
        in_comment = False
      continue
    if in_quote is not None:
      buf.append(ch)
      if escape:
        escape = False
      elif ch == "\\":
        escape = True
      elif ch == in_quote:
        in_quote = None
      continue
    if ch == "#":
      in_comment = True
      continue
    if ch in ("'", '"'):
      in_quote = ch
      buf.append(ch)
      continue
    if ch == "(":
      paren_depth += 1
      buf.append(ch)
    elif ch == ")":
      paren_depth -= 1
      if paren_depth == 0:
        parts.append("".join(buf))
        buf.clear()
        break
      buf.append(ch)
    elif ch == "[":
      bracket_depth += 1
      buf.append(ch)
    elif ch == "]":
      bracket_depth = max(0, bracket_depth - 1)
      buf.append(ch)
    elif ch == "{":
      brace_depth += 1
      buf.append(ch)
    elif ch == "}":
      brace_depth = max(0, brace_depth - 1)
      buf.append(ch)
    elif (
        ch == ","
        and paren_depth == 1
        and bracket_depth == 0
        and brace_depth == 0
    ):
      parts.append("".join(buf))
      buf.clear()
    else:
      buf.append(ch)
  if paren_depth > 0 and buf:
    parts.append("".join(buf))
  arg_names: list[str] = []
  for part in parts:
    token = part.split(":", 1)[0].split("=", 1)[0].strip().lstrip("*")
    if token and token.isidentifier() and token not in ("self", "cls"):
      arg_names.append(token)
  return arg_names


def _advance_triple_quote_state(line: str, in_triple: str | None) -> str | None:
  """Tracks multi-line triple-quoted string state across one source line."""
  if in_triple is None and '"""' not in line and "'''" not in line:
    return None
  if in_triple is not None and in_triple not in line:
    return in_triple
  n = len(line)
  i = 0
  in_single: str | None = None
  while i < n:
    ch = line[i]
    if in_triple is not None:
      if ch == "\\":
        i += 2
        continue
      if line.startswith(in_triple, i):
        in_triple = None
        i += 3
        continue
      i += 1
      continue
    if in_single is not None:
      if ch == "\\":
        i += 2
        continue
      if ch == in_single:
        in_single = None
      i += 1
      continue
    if ch == "#":
      break
    if line.startswith('"""', i):
      in_triple = '"""'
      i += 3
      continue
    if line.startswith("'''", i):
      in_triple = "'''"
      i += 3
      continue
    if ch in ("'", '"'):
      in_single = ch
    i += 1
  return in_triple


def _extract_stub_symbols_regex_fallback(
    source: str,
    mod_prefix: str,
    rel_src: str,
    records: list[ExtractedSymbol],
    seen: set[str],
    max_symbols: int,
    *,
    deadline: float | None = None,
) -> None:
  """Lightweight triple-quote-aware fallback for truncated `.pyi` stubs."""
  class_stack: list[tuple[int, str]] = []
  in_triple: str | None = None
  lines = source.splitlines()
  for line_idx, raw_line in enumerate(lines):
    lineno = line_idx + 1
    if len(records) >= max_symbols:
      return
    if (
        deadline is not None
        and (lineno & 1023) == 0
        and time.monotonic() >= deadline
    ):
      return
    was_in_triple = in_triple is not None
    in_triple = _advance_triple_quote_state(raw_line, in_triple)
    if was_in_triple:
      continue
    match = _STUB_CLASS_DEF_RE.match(raw_line)
    if not match:
      continue
    indent_len = len(match.group(1).expandtabs(4))
    kw, sym_name = match.group(2), match.group(3)
    if kw == "def" and not raw_line[match.end() :].startswith(("(", "[")):
      continue
    while class_stack and class_stack[-1][0] >= indent_len:
      class_stack.pop()
    # Ignore private classes and all definitions nested inside them (matching
    # `_walk_stub_body`) using an empty-qual sentinel on `class_stack`.
    in_skipped_scope = any(not qual_entry for _, qual_entry in class_stack)
    if in_skipped_scope or sym_name.startswith("_"):
      if kw == "class":
        class_stack.append((indent_len, ""))
      continue
    parent_qual = class_stack[-1][1] if class_stack else mod_prefix
    qual = f"{parent_qual}.{sym_name}" if parent_qual else sym_name
    if kw == "class":
      if qual not in seen:
        seen.add(qual)
        records.append(
            ExtractedSymbol(
                symbol=qual,
                parent=parent_qual,
                kind="class",
                source_path=f"{rel_src}:{lineno}",
            )
        )
      class_stack.append((indent_len, qual))
    else:
      if qual in seen:
        continue
      seen.add(qual)
      def_header = _collect_def_signature_text(lines, line_idx, match.end())
      arg_names = _extract_balanced_def_params(def_header, match.end())
      records.append(
          ExtractedSymbol(
              symbol=qual,
              parent=parent_qual,
              kind="method" if class_stack else "func",
              signature=_truncate(
                  f"({', '.join(arg_names)})", MAX_SIGNATURE_CHARS
              ),
              source_path=f"{rel_src}:{lineno}",
          )
      )


def extract_nxopen_stubs(
    stub_dirs: Sequence[str | os.PathLike[str]],
    *,
    max_files: int = MAX_SAMPLE_FILES,
    max_symbols: int = MAX_EXTRACTED_SYMBOLS,
    default_prefix: str = "NXOpen",
    max_bytes: int = MAX_STUB_FILE_BYTES,
    parse_deadline_s: float = DEFAULT_STUB_PARSE_DEADLINE_S,
    deadline: float | None = None,
) -> list[ExtractedSymbol]:
  """AST-walks `.pyi` / `.py` stubs read-only without executing imports.

  Prioritizes core `NXOpen` namespaces (`__init__`, `Features`, `UF`,
  `Assemblies`, `GeometricUtilities`, `GeometricAnalysis`, etc.) ahead of
  alphabetical secondary modules (`AEC`, `BlockStyler`, `CAE`, `CAM`), and
  recovers symbols from truncated large `.pyi` stubs rather than dropping them.

  Args:
    stub_dirs: Directories containing `.pyi` or `.py` package files.
    max_files: Maximum number of stub files to parse.
    max_symbols: Maximum number of symbols to extract.
    default_prefix: Root module prefix when files sit directly in `stub_dirs`.
    max_bytes: Maximum bytes read per stub file.
    parse_deadline_s: Wall-clock budget in seconds when `deadline` is omitted.
    deadline: Optional shared monotonic deadline spanning walk and parse.

  Returns:
    List of `ExtractedSymbol` records.
  """
  records: list[ExtractedSymbol] = []
  seen: set[str] = set()
  submodule_aliases: list[tuple[str, str]] = []
  is_nx = default_prefix.lower() == "nxopen"
  parse_deadline = (
      deadline
      if deadline is not None
      else time.monotonic() + max(0.2, float(parse_deadline_s))
  )
  files = _iter_bounded_files(
      stub_dirs,
      frozenset({".pyi", ".py"}),
      max_files,
      deadline=parse_deadline,
      entry_priority_key=_nx_entry_priority_key if is_nx else None,
  )
  secondary_counts: dict[str, int] = {}

  for root, fpath in files:
    remaining_s = parse_deadline - time.monotonic()
    if remaining_s <= 0.0:
      break
    rel_no_ext = fpath.relative_to(root).with_suffix("")
    is_init = fpath.stem == "__init__"
    parts = [p for p in rel_no_ext.parts if p != "__init__"]
    if root.name == default_prefix and (
        not parts or parts[0] != default_prefix
    ):
      parts = [default_prefix, *parts]
    mod_prefix = ".".join(parts) if parts else default_prefix
    rel_src = fpath.relative_to(root).as_posix()

    file_cap = max_symbols
    secondary_key = ""
    if is_nx and len(parts) >= 2 and parts[0].lower() == "nxopen":
      top_sub = parts[1].lower()
      if top_sub not in _NX_PRIORITY_SUBMODULES:
        secondary_key = top_sub
        used = secondary_counts.get(secondary_key, 0)
        remaining_sub = MAX_NX_SECONDARY_SUBMODULE_SYMBOLS - used
        if remaining_sub <= 0:
          continue
        file_cap = min(max_symbols, len(records) + remaining_sub)

    try:
      if (
          fpath.stat().st_size >= _LARGE_STUB_BYTES_THRESHOLD
          and remaining_s < 0.5
      ):
        break
    except OSError:
      continue
    source = _read_bounded_text(fpath, max_bytes=max_bytes)
    if not source.strip():
      continue
    before_count = len(records)
    # Skip uninterruptible `ast.parse` on huge >=8 MB stubs (and on 2-8 MB
    # stubs when remaining budget is tight) so regex fallback stays bounded.
    remaining_s = parse_deadline - time.monotonic()
    use_ast = len(source) < _LARGE_STUB_BYTES_THRESHOLD or (
        len(source) < _LARGE_STUB_AST_MAX_BYTES and remaining_s > 6.0
    )
    tree = (
        _parse_stub_source_with_trim(source, deadline=parse_deadline)
        if use_ast
        else None
    )
    if tree is not None:
      _walk_stub_body(
          tree.body,
          mod_prefix,
          rel_src,
          records,
          seen,
          file_cap,
          is_init=is_init,
          root_pkg=default_prefix,
          submodule_aliases=submodule_aliases,
      )
    else:
      _extract_stub_symbols_regex_fallback(
          source,
          mod_prefix,
          rel_src,
          records,
          seen,
          file_cap,
          deadline=parse_deadline,
      )
    if secondary_key:
      secondary_counts[secondary_key] = secondary_counts.get(
          secondary_key, 0
      ) + (len(records) - before_count)
    if len(records) >= max_symbols:
      break

  # Propagate `__init__.py` submodule re-exports (e.g.
  # `cadquery.occ_impl.exporters` -> `cadquery.exporters`) so aliased symbols
  # verify cleanly in the local index.
  if submodule_aliases and len(records) < max_symbols:
    snapshot = list(records)
    for src_prefix, dst_prefix in submodule_aliases:
      dot_src = f"{src_prefix}."
      for rec in snapshot:
        if len(records) >= max_symbols:
          break
        if rec.symbol.startswith(dot_src):
          aliased = dst_prefix + rec.symbol[len(src_prefix) :]
          if aliased not in seen:
            seen.add(aliased)
            records.append(
                ExtractedSymbol(
                    symbol=aliased,
                    parent=dst_prefix,
                    kind=rec.kind,
                    signature=rec.signature,
                    doc_snippet=rec.doc_snippet,
                    source_path=rec.source_path,
                    is_sample=rec.is_sample,
                )
            )
  return records


# ---------------------------------------------------------------------------
# 4. Cadence Allegro (`DOC/FUNCS/*.txt` + `.il` samples + `listFunctions`)
# ---------------------------------------------------------------------------


def _extract_allegro_inline_signature(text: str, func_name: str) -> str:
  """Extracts an inline C-style or Lisp-style SKILL prototype if unlabeled."""
  if not text or not func_name:
    return ""
  lines = text.splitlines()[:60]
  esc = re.escape(func_name)
  call_re = re.compile(rf"(?:\(\s*{esc}(?=\s|\))|\b{esc}\s*\()")
  for start_idx, line in enumerate(lines):
    match = call_re.search(line)
    if not match:
      continue
    chunk = line[match.start() :]
    depth = 0
    started = False
    collected: list[str] = []
    for cur_idx in range(start_idx, min(len(lines), start_idx + 8)):
      segment = chunk if cur_idx == start_idx else lines[cur_idx].strip()
      if not segment:
        break
      collected.append(segment)
      for ch in segment:
        if ch == "(":
          depth += 1
          started = True
        elif ch == ")":
          depth -= 1
      if started and depth <= 0:
        break
    proto = " ".join(collected)
    if proto and "(" in proto:
      return _truncate(proto[:240], MAX_SIGNATURE_CHARS)
  return ""


def extract_allegro_doc_funcs(
    funcs_dir: str | os.PathLike[str],
    *,
    max_files: int = MAX_EXTRACTED_SYMBOLS,
) -> list[ExtractedSymbol]:
  """Parses Cadence Allegro `DOC/FUNCS/*.txt` plain-text SKILL reference files.

  Handles uppercase, title-case, and underlined section headers (`Syntax:`,
  `Synopsis:`, `Usage:`, `Function:`, `Description:`) as well as inline
  prototypes when a SPB 24.1 doc file omits an explicit `SYNTAX:` label.

  Args:
    funcs_dir: Path to `%CDSROOT%/share/pcb/examples/skill/DOC/FUNCS`.
    max_files: Maximum number of `.txt` files to parse.

  Returns:
    List of extracted `ExtractedSymbol` records.
  """
  root = pathlib.Path(funcs_dir)
  if not root.is_dir():
    return []
  records: list[ExtractedSymbol] = []
  try:
    txt_files = sorted(root.glob("*.txt"))[:max_files]
  except OSError:
    return []

  for fpath in txt_files:
    text = _read_bounded_text(fpath, max_bytes=32768)
    if not text.strip():
      continue
    func_name = fpath.stem
    sections: dict[str, list[str]] = {}
    current_section = ""
    for line in text.splitlines():
      m = _ALLEGRO_SECTION_RE.match(line)
      if m:
        raw_hdr = " ".join(m.group(1).upper().split())
        current_section = _ALLEGRO_SECTION_ALIASES.get(raw_hdr, raw_hdr)
        rest = (m.group(2) or "").strip()
        sections.setdefault(current_section, [])
        if rest and not _ALLEGRO_UNDERLINE_RE.match(rest):
          sections[current_section].append(rest)
      elif current_section:
        stripped = line.strip()
        if stripped and not _ALLEGRO_UNDERLINE_RE.match(stripped):
          sections[current_section].append(stripped)

    name_desc_fallback = ""
    if sections.get("NAME"):
      first_name_line = sections["NAME"][0].strip()
      name_match = _ALLEGRO_NAME_LINE_RE.match(first_name_line)
      if name_match:
        cand_tok = name_match.group(1).strip()
        if cand_tok and _ALLEGRO_SKILL_IDENT_RE.fullmatch(cand_tok):
          func_name = cand_tok
        if name_match.group(2):
          name_desc_fallback = name_match.group(2).strip()
      else:
        prefix_tokens = first_name_line.lstrip("( \t").split("(", 1)[0].split()
        if prefix_tokens:
          name_tok = prefix_tokens[0].strip()
          if name_tok and _ALLEGRO_SKILL_IDENT_RE.fullmatch(name_tok):
            func_name = name_tok

    syntax = _truncate(
        " ".join(sections.get("SYNTAX", ()))[:240], MAX_SIGNATURE_CHARS
    )
    if not syntax:
      syntax = _extract_allegro_inline_signature(text, func_name)
    desc_text = " ".join(sections.get("DESCRIPTION", ())) or name_desc_fallback
    desc = _truncate(desc_text[:240], MAX_DOC_SNIPPET_CHARS)
    records.append(
        ExtractedSymbol(
            symbol=func_name,
            parent="axl",
            kind="func",
            signature=syntax,
            doc_snippet=desc,
            source_path=f"DOC/FUNCS/{fpath.name}",
        )
    )
  return records


def index_allegro_skill_samples(
    skill_dirs: Sequence[str | os.PathLike[str]],
    *,
    max_files: int = MAX_ALLEGRO_SAMPLE_FILES,
) -> list[ExtractedSymbol]:
  """Indexes Allegro SKILL `.il` vendor sample scripts.

  Args:
    skill_dirs: Directories containing `.il` sample files.
    max_files: Maximum number of `.il` files to scan.

  Returns:
    List of `ExtractedSymbol` records with `is_sample=True`.
  """
  records: list[ExtractedSymbol] = []
  seen: set[tuple[str, str]] = set()
  files = _iter_bounded_files(skill_dirs, frozenset({".il"}), max_files)

  for root, fpath in files:
    text = _read_bounded_text(fpath)
    if not text:
      continue
    rel = fpath.relative_to(root).as_posix()
    for m in _SKILL_DEFUN_RE.finditer(text):
      fn_name = m.group(1)
      params = _truncate(m.group(2), 100)
      key = (fn_name, rel)
      if key in seen:
        continue
      seen.add(key)
      records.append(
          ExtractedSymbol(
              symbol=f"allegro.sample.{fn_name}",
              parent="allegro.sample",
              kind="sample",
              signature=f"({fn_name} ({params}))",
              doc_snippet=f"SKILL sample procedure in {rel}",
              source_path=rel,
              is_sample=True,
          )
      )
    for m in _SKILL_AXL_CALL_RE.finditer(text):
      axl_fn = m.group(1)
      key = (axl_fn, rel)
      if key in seen:
        continue
      seen.add(key)
      records.append(
          ExtractedSymbol(
              symbol=f"allegro.sample.{axl_fn}",
              parent="allegro.sample",
              kind="sample",
              signature=f"({axl_fn} ...)",
              doc_snippet=f"Used in SKILL sample {rel}",
              source_path=rel,
              is_sample=True,
          )
      )
    if len(records) >= MAX_EXTRACTED_SYMBOLS:
      break
  return records[:MAX_EXTRACTED_SYMBOLS]


# ---------------------------------------------------------------------------
# 5. Unified Read-Only Suite Dispatcher (Fail-Open)
# ---------------------------------------------------------------------------


def _version_dir_sort_key(
    path: pathlib.Path,
) -> tuple[int, tuple[int, ...], str]:
  """Sorts versioned install dirs numerically (e.g. NX2412 > NX9 > NXViewer)."""
  name = path.name
  nums = tuple(int(part) for part in re.findall(r"\d+", name))
  return (1 if nums else 0, nums, name.lower())


def _discover_solidworks_roots() -> list[pathlib.Path]:
  """Discovers local SolidWorks install roots, preferring `.tlb`-bearing dirs."""
  roots: list[pathlib.Path] = []
  env_sw = os.environ.get("SOLIDWORKS_ROOT", "").strip()
  if env_sw:
    roots.append(pathlib.Path(env_sw))
  if os.name == "nt":
    sw_corp = pathlib.Path(r"C:\Program Files\SOLIDWORKS Corp")
    if sw_corp.is_dir():
      with contextlib.suppress(OSError):
        cands = list(sw_corp.glob("SOLIDWORKS*"))
        cands.sort(
            key=lambda p: (
                1 if (p / "sldworks.tlb").is_file() else 0,
                1 if p.name.lower() == "solidworks" else 0,
                _version_dir_sort_key(p),
            ),
            reverse=True,
        )
        roots.extend(cands)
    roots.append(pathlib.Path(r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS"))
  return _dedupe_existing_dirs(roots)


def _discover_creo_roots() -> list[pathlib.Path]:
  """Discovers local PTC Creo roots from env vars and Windows defaults."""
  roots: list[pathlib.Path] = []
  for env_key in ("CREO_ROOT", "PTC_CREO_ROOT", "PRO_DIRECTORY"):
    val = os.environ.get(env_key, "").strip()
    if val:
      roots.append(pathlib.Path(val))
  if os.name == "nt":
    ptc_base = pathlib.Path(r"C:\Program Files\PTC")
    if ptc_base.is_dir():
      with contextlib.suppress(OSError):
        roots.extend(
            sorted(
                ptc_base.glob("Creo *"), key=_version_dir_sort_key, reverse=True
            )
        )
  return _dedupe_existing_dirs(roots)


def _discover_nx_roots() -> list[pathlib.Path]:
  """Discovers local Siemens NX installation roots from env vars and defaults."""
  roots: list[pathlib.Path] = []
  for env_key in ("UGII_BASE_DIR", "NX_ROOT"):
    val = os.environ.get(env_key, "").strip()
    if val:
      roots.append(pathlib.Path(val))
  if os.name == "nt":
    for base in (
        pathlib.Path(r"C:\Program Files\Siemens"),
        pathlib.Path(r"C:\Siemens"),
    ):
      if base.is_dir():
        with contextlib.suppress(OSError):
          roots.extend(
              sorted(base.glob("NX*"), key=_version_dir_sort_key, reverse=True)
          )
  return _dedupe_existing_dirs(roots)


def _discover_allegro_roots() -> list[pathlib.Path]:
  """Discovers local Cadence Allegro roots from env vars and Windows defaults."""
  roots: list[pathlib.Path] = []
  for env_key in ("CDSROOT", "ALLEGRO_ROOT"):
    val = os.environ.get(env_key, "").strip()
    if val:
      roots.append(pathlib.Path(val))
  if os.name == "nt":
    cadence_base = pathlib.Path(r"C:\Cadence")
    if cadence_base.is_dir():
      with contextlib.suppress(OSError):
        roots.extend(
            sorted(
                cadence_base.glob("SPB_*"),
                key=_version_dir_sort_key,
                reverse=True,
            )
        )
  return _dedupe_existing_dirs(roots)


def _dedupe_existing_dirs(paths: Sequence[pathlib.Path]) -> list[pathlib.Path]:
  seen: set[str] = set()
  existing: list[pathlib.Path] = []
  for cand in paths:
    key = str(cand).lower()
    if key in seen:
      continue
    seen.add(key)
    if cand.is_dir():
      existing.append(cand)
  return existing


def extract_local_suite_index(
    suite: str,
    *,
    version: str = "",
    site_packages_dirs: Sequence[str | os.PathLike[str]] | None = None,
    load_typelib: Callable[[str], Any] | None = None,
) -> ExtractionResult:
  """Auto-discovers and extracts local CAD/EDA API symbols on this machine.

  Strictly read-only and fail-open: returns an empty `ExtractionResult` when
  the requested CAD suite is not installed locally on this host.

  Args:
    suite: Canonical suite name (`creo`, `solidworks`, `nx`, `allegro`,
      `build123d`, or `cadquery`).
    version: Optional caller-supplied version string.
    site_packages_dirs: Optional override site-packages directories for
      `build123d` / `cadquery` AST extraction.
    load_typelib: Optional typelib loader override for `solidworks` / `creo`.

  Returns:
    `ExtractionResult` containing extracted symbols and invalidation inputs.
  """
  canon = (suite or "").strip().lower()
  try:
    if canon in ("build123d", "cadquery"):
      sp_dirs = (
          [pathlib.Path(p) for p in site_packages_dirs]
          if site_packages_dirs is not None
          else _discover_python_venv_site_packages()
      )
      for sp in sp_dirs:
        pkg_dir = sp / canon
        if not pkg_dir.is_dir():
          continue
        recs = extract_nxopen_stubs([pkg_dir], default_prefix=canon)
        example_dir = pkg_dir / "examples"
        if example_dir.is_dir():
          recs.extend(index_python_vendor_samples([example_dir], suite=canon))
        pkg_ver = _read_dist_info_version(sp, canon)
        pkg_versions = {canon: pkg_ver} if pkg_ver else {}
        return ExtractionResult(
            suite=canon,
            version=version or pkg_ver,
            records=tuple(recs),
            package_versions=types.MappingProxyType(pkg_versions),
        )
      return ExtractionResult(suite=canon, version=version)

    if canon == "allegro":
      for root in _discover_allegro_roots():
        funcs_dir = (
            root / "share" / "pcb" / "examples" / "skill" / "DOC" / "FUNCS"
        )
        skill_dir = root / "share" / "pcb" / "examples" / "skill"
        recs = extract_allegro_doc_funcs(funcs_dir)
        recs.extend(index_allegro_skill_samples([skill_dir]))
        if recs:
          det_ver = version or root.name
          bins = tuple(
              str(p)
              for p in (root / "tools" / "bin" / "allegro.exe",)
              if p.is_file()
          )
          return ExtractionResult(
              suite="allegro",
              version=det_ver,
              records=tuple(recs),
              binary_paths=bins,
          )

    if canon == "nx":
      for root in _discover_nx_roots():
        stub_candidates: list[pathlib.Path] = []
        for rel in (
            ("UGOPEN", "pythonStubs", "NXOpen"),
            ("UGOPEN", "pythonStubs"),
            ("NXBIN", "python", "NXOpen"),
        ):
          cand = root.joinpath(*rel)
          if cand.is_dir():
            # Avoid scanning both a parent dir and its immediate NXOpen child.
            if any(
                cand == existing or existing.parent == cand
                for existing in stub_candidates
            ):
              continue
            stub_candidates.append(cand)
        if not stub_candidates:
          fallback_py = root / "NXBIN" / "python"
          if fallback_py.is_dir():
            stub_candidates.append(fallback_py)
        sample_dir = root / "UGOPEN" / "SampleNXOpenApplications" / "Python"
        nx_deadline = time.monotonic() + DEFAULT_NX_EXTRACT_BUDGET_S
        recs = extract_nxopen_stubs(
            stub_candidates,
            max_files=MAX_NX_STUB_FILES,
            max_symbols=MAX_NX_EXTRACTED_SYMBOLS,
            default_prefix="NXOpen",
            deadline=nx_deadline - 2.0,
        )
        recs.extend(
            index_python_vendor_samples(
                [sample_dir], suite="nx", deadline=nx_deadline
            )
        )
        if recs:
          det_ver = version or root.name
          bins = tuple(
              str(p)
              for p in (root / "NXBIN" / "run_journal.exe",)
              if p.is_file()
          )
          return ExtractionResult(
              suite="nx",
              version=det_ver,
              records=tuple(recs),
              binary_paths=bins,
          )

    if canon == "solidworks":
      for root in _discover_solidworks_roots():
        tlbs = [
            p
            for p in (
                root / "sldworks.tlb",
                root / "swconst.tlb",
                root / "swcommands.tlb",
                root / "Simulation" / "cosworks.tlb",
                root / "cosworks.tlb",
            )
            if p.is_file()
        ]
        sample_dirs = [root / "samples", root / "api"]
        recs = extract_typelib_symbols(tlbs, load_typelib=load_typelib)
        recs.extend(index_com_vendor_samples(sample_dirs, suite="solidworks"))
        if recs:
          return ExtractionResult(
              suite="solidworks",
              version=version or root.name,
              records=tuple(recs),
              binary_paths=tuple(str(p) for p in tlbs),
          )

    if canon == "creo":
      for root in _discover_creo_roots():
        tlbs = [
            p
            for p in (
                root / "Common Files" / "x86e_win64" / "obj" / "pfclscom.exe",
                root / "Common Files" / "x86e_win64" / "obj" / "pfcacom.dll",
            )
            if p.is_file()
        ]
        sample_dirs = [root / "Common Files" / "vbapi" / "vbapi_examples"]
        recs = extract_typelib_symbols(tlbs, load_typelib=load_typelib)
        recs.extend(index_com_vendor_samples(sample_dirs, suite="creo"))
        if recs:
          return ExtractionResult(
              suite="creo",
              version=version or root.name,
              records=tuple(recs),
              binary_paths=tuple(str(p) for p in tlbs),
          )
  except Exception:  # pylint: disable=broad-exception-caught
    # Strictly fail-open: local extraction must never crash tool calls.
    return ExtractionResult(suite=canon, version=version)

  return ExtractionResult(suite=canon, version=version)
