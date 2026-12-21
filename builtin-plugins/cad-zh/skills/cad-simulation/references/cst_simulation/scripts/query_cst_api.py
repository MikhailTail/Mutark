#!/usr/bin/env python3
"""Zero-dependency CLI and library to query the CST Studio Suite API catalog.

Searches Schema 1.3 (`vendor`, `module`, `signature`, `purpose`, `layer`,
`solver`, `verified`) entries across 12 CST Studio Suite layers (`vba_3d`,
`vba_des`, `vba_pcb`, `python_interface`, `python_results`, `python_eda`,
`idem_cli`, `sax_basic`, `cli`, `fest3d`, `spark3d`, `opera`) and 9 solvers
(`time_domain`, `frequency_domain`, `eigenmode`, `integral_equation`,
`asymptotic`, `circuit`, `pcb`, `idem`, `common`) with literal-first, regex,
and field-weighted BM25F ranking.

Loads `cst_api_catalog.json.gz` (< 0.20 s cold start), overlays any newly added
rows from `../references/*.md`, and falls back cleanly to parsing
`../references/*.md` directly when `cst_api_catalog.json.gz` is absent.
"""

from __future__ import annotations

import gc
import json
import os
import re
import sys
import types
import zlib

TYPE_CHECKING = False
if TYPE_CHECKING:
  # pylint: disable=g-import-not-at-top
  import argparse
  from collections.abc import Iterable, Mapping, Sequence
  import pathlib
  from typing import Any
  # pylint: enable=g-import-not-at-top

SCHEMA_VERSION = "1.3"
EXPECTED_COLUMNS: tuple[str, ...] = (
    "vendor",
    "module",
    "signature",
    "purpose",
    "layer",
    "solver",
    "verified",
)



def _load_search_core() -> Any:
  """Loads sibling `search_core.py` across standalone, dynamic, and package runs."""
  here = os.path.dirname(os.path.abspath(__file__))
  for base in (here, os.path.dirname(os.path.realpath(__file__)), os.path.normpath(os.path.join(here, "..", "..", "em_tool_router", "scripts"))):
    cand = os.path.join(base, "search_core.py")
    if os.path.isfile(cand):
      mod_name = f"_em_search_core_{os.path.realpath(cand)}"
      cached = sys.modules.get(mod_name)
      if cached is not None:
        return cached
      with open(cand, "rb") as fp:
        src = fp.read()
      mod = types.ModuleType(mod_name)
      mod.__file__ = cand
      sys.modules[mod_name] = mod
      exec(compile(src, cand, "exec"), mod.__dict__)  # pylint: disable=exec-used
      return mod
  raise FileNotFoundError(
      f"Cannot locate sibling search_core.py next to {__file__}"
  )


_CORE: Any = _load_search_core()

VALID_LAYERS: tuple[str, ...] = _CORE.CST_LAYERS
VALID_SOLVERS: tuple[str, ...] = _CORE.CST_SOLVERS
VALID_VERIFIED_VALUES: tuple[str, ...] = _CORE.VALID_VERIFIED_VALUES
VERIFIED_ALIASES: dict[str, str] = dict(_CORE.VERIFIED_ALIASES)
LAYER_ALIASES: dict[str, str] = dict(_CORE.CST_LAYER_ALIASES)
SOLVER_ALIASES: dict[str, str] = dict(_CORE.CST_SOLVER_ALIASES)
_PYTHON_UMBRELLA_LAYERS: frozenset[str] = _CORE.CST_PYTHON_LAYERS
_VBA_UMBRELLA_LAYERS: frozenset[str] = _CORE.CST_VBA_LAYERS

_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(?:\|\s*:?-{2,}:?\s*)+\|?\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_SINGLE_CODE_SPAN = re.compile(r"^`([^`]+)`$")
_API_HEADER_FIRST = re.compile(
    r"^(?:calling\s+language|language|module|interface|category|namespace|"
    r"context|scope|file\s*/\s*section|driver\s*/\s*tool|tool\s+source)",
    re.IGNORECASE,
)
_API_HEADER_LAST = re.compile(
    r"^(?:purpose|description|summary|behavior|notes|usage|effect)",
    re.IGNORECASE,
)

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uffef]"
)
_DEID_PATTERNS: list[str] = []
_DEID_PATTERNS.append(r"[A-Za-z]:\\Users\\[^\s\\\"')]+")
_DEID_RE = re.compile(r"(?:" + r"|".join(_DEID_PATTERNS) + r")")
_STOPWORDS: frozenset[str] = frozenset(_CORE.STOPWORDS)

_CACHE: dict[tuple[str, str], dict[str, Any]] = {}
_CACHED_CATALOG: Any = True


def clean_str(s: str, max_len: int = 220) -> str:
  """Normalizes one catalog cell to single-line ASCII without table pipes."""
  import html  # pylint: disable=g-import-not-at-top

  s = html.unescape(s or "")
  s = s.replace("\u2192", "->").replace("\u2014", "-").replace("\u2013", "-")
  s = _CJK_RE.sub("", s)
  s = _DEID_RE.sub("<path>", s)
  s = s.encode("ascii", errors="ignore").decode("ascii")
  s = re.sub(r"\s+", " ", s).strip()
  s = s.replace("|", "/")
  if len(s) > max_len:
    s = s[: max_len - 3].rstrip() + "..."
  return s


def normalize_layer(layer: str) -> str:
  """Normalizes a user `--layer` value to a canonical CST layer token."""
  raw = (layer or "").strip().lower().replace("-", "_").replace(" ", "_")
  if not raw or raw == "all":
    return ""
  if raw in ("python", "py"):
    return "python_interface"
  return LAYER_ALIASES.get(raw, raw)


def normalize_solver(solver: str) -> str:
  """Normalizes a user `--solver` value to a canonical CST solver token."""
  raw = (solver or "").strip().lower().replace("-", "_").replace(" ", "_")
  if not raw or raw == "all":
    return ""
  return SOLVER_ALIASES.get(raw, raw)


def normalize_verified(verified: str) -> str:
  """Normalizes a user `--verified` value to a canonical Schema 1.3 token."""
  raw = (verified or "").strip()
  if not raw or raw.lower() == "all":
    return ""
  if raw in VALID_VERIFIED_VALUES:
    return raw
  key = re.sub(r"[\s_-]+", "_", raw.lower())
  return VERIFIED_ALIASES.get(key, VERIFIED_ALIASES.get(raw.lower(), raw))


def infer_cst_verified(purpose: str = "", signature: str = "") -> str:
  """Infers default `verified` value for 4-col/6-col fallback or overlay rows."""
  pl = (purpose or "").strip()
  sl = (signature or "").strip().lower()
  if (
      pl.startswith("NOT verified")
      or "not verified" in pl.lower()
      or "plot.resetview" in sl
  ):
    return "NOT verified"
  return "doc-only"


def infer_cst_layer(
    module: str,
    signature: str = "",
    purpose: str = "",
    md_filename: str = "",
) -> str:
  """Infers canonical CST Studio Suite API layer from module, sig, and file."""
  del purpose
  ml = module.strip().lower()
  sl = signature.strip().lower()
  fl = os.path.basename(md_filename).lower()

  if "idem" in ml or sl.startswith("idemmp_") or "idem_cli" in fl:
    return "idem_cli"
  if "fest3d" in ml or sl.startswith("fest3d"):
    return "fest3d"
  if "spark3d" in ml or sl.startswith("spark3d"):
    return "spark3d"
  if "opera" in ml or "operapy" in ml or sl.startswith(("opera.", "operapy.")):
    return "opera"
  if "sax_basic" in ml or "sax basic" in ml or "saxbasic" in ml:
    return "sax_basic"
  if (
      ml.startswith("batch cli")
      or ml.startswith("cst cli")
      or "cst design environment" in sl
      or "cst_design_environment" in sl
      or "antenna_magus" in ml
      or "antenna magus" in ml
      or "wasp-net" in ml
  ):
    return "cli"
  if (
      "cst.eda" in ml
      or "cst_eda" in ml
      or "pcb_api" in ml
      or "geometry2d" in ml
      or sl.startswith(
          ("cst.eda.", "cst_eda_interface.", "pcb_api.", "geometry2d.")
      )
  ):
    return "python_eda"
  if (
      "cst.results" in ml
      or "cst.asymptotic" in ml
      or "cst.radar" in ml
      or sl.startswith(("cst.results.", "cst.asymptotic.", "cst.radar."))
  ):
    return "python_results"
  if (
      "cst.interface" in ml
      or "cst.units" in ml
      or "python\\source" in ml
      or "python/source" in ml
      or ml.startswith("python")
      or sl.startswith(("cst.interface.", "cst.units."))
  ):
    return "python_interface"
  if (
      "vba_pcb" in ml
      or "mergedprojects\\pcb" in ml
      or "mergedprojects/pcb" in ml
      or ("pcb" in ml and "vba" in ml)
  ):
    return "vba_pcb"
  if (
      "vba_des" in ml
      or "design studio" in ml
      or "mergedprojects\\des" in ml
      or "mergedprojects/des" in ml
  ):
    return "vba_des"
  if "eda_pcb" in fl:
    return "python_eda"
  return "vba_3d"


def infer_cst_solver(
    layer: str,
    module: str,
    signature: str = "",
    purpose: str = "",
) -> str:
  """Infers canonical CST Studio Suite solver token from layer, module, and sig."""
  ml = module.strip().lower()
  sl = signature.strip().lower()
  pl = purpose.strip().lower()
  comb = f"{ml} {sl} {pl}"

  if layer == "idem_cli":
    return "idem"
  if layer in ("vba_pcb", "python_eda"):
    return "pcb"
  if layer == "vba_des":
    return "circuit"
  if layer == "fest3d":
    return "frequency_domain"
  if layer == "spark3d":
    return "eigenmode" if "eigen" in comb else "frequency_domain"
  if (
      "cst.asymptotic" in ml
      or "cst.radar" in ml
      or "asymptoticsolver" in sl
      or " -a " in f" {sl} "
  ):
    return "asymptotic"
  if "eigenmodesolver" in sl or "qfactor" in sl or " -e " in f" {sl} ":
    return "eigenmode"
  if "iesolver" in sl or " -i " in f" {sl} " or "integral equation" in comb:
    return "integral_equation"
  if (
      "fdsolver" in sl
      or "floquetport" in sl
      or "meshada" in sl
      or " -f " in f" {sl} "
      or "time-harmonic" in comb
      or "frequency domain solver" in comb
  ):
    return "frequency_domain"
  if (
      " -t " in f" {sl} "
      or "arfilter" in sl
      or "timemonitor" in sl
      or "timesignal" in sl
      or "picsolver" in sl
      or "particlebeam" in sl
      or "wakefield" in comb
      or "time domain" in comb
      or "t-solver" in comb
  ):
    return "time_domain"
  if (
      "pcbs" in ml
      or "interfacepcbs" in sl
      or "pi_solver" in sl
      or "pisolver" in sl
  ):
    return "pcb"
  if "schematic" in sl or "execute_vba_code" in sl or "new_ds" in sl:
    return "circuit"
  return "common"


def infer_cst_layer_and_solver(
    module: str,
    signature: str = "",
    purpose: str = "",
    md_filename: str = "",
) -> tuple[str, str]:
  """Returns `(layer, solver)` for a CST Studio Suite catalog entry."""
  layer = infer_cst_layer(module, signature, purpose, md_filename)
  solver = infer_cst_solver(layer, module, signature, purpose)
  return layer, solver


def _split_table_row(line: str) -> list[str]:
  """Splits a Markdown table row on unescaped pipes and unwraps code spans."""
  cells: list[str] = []
  for raw in _CELL_SPLIT.split(line.strip().strip("|")):
    cell = raw.strip().replace("\\|", "|")
    m = _SINGLE_CODE_SPAN.match(cell)
    cells.append(m.group(1) if m else cell)
  return cells


def _strip_inline_markdown(cell: str) -> str:
  """Removes code-span backticks and bold markers from a table cell."""
  s = cell.replace("`", "").replace("**", "")
  return re.sub(r"\s+", " ", s).strip()


def _is_api_header(cells: Sequence[str]) -> bool:
  """Returns whether table header cells denote a 3-column API table."""
  return (
      len(cells) == 3
      and bool(_API_HEADER_FIRST.match(cells[0]))
      and bool(_API_HEADER_LAST.match(cells[2]))
  )


def iter_api_table_rows(
    lines: Sequence[str],
) -> Iterable[tuple[str, str, str]]:
  """Yields `(module, signature, purpose)` from 3-column API tables."""
  i = 0
  n = len(lines)
  while i < n:
    if i + 1 < n and _TABLE_SEP.match(lines[i + 1].strip()):
      header = _split_table_row(lines[i])
      j = i + 2
      while j < n and "|" in lines[j] and lines[j].strip():
        if _is_api_header(header):
          cells = _split_table_row(lines[j])
          if len(cells) == 3 and all(cells):
            yield cells[0], cells[1], cells[2]
        j += 1
      i = j
      continue
    i += 1


def parse_reference_tables(refs_dir: str | pathlib.Path) -> list[list[str]]:
  """Parses all 3-column API tables in `refs_dir/*.md` into Schema 1.3 rows."""
  import glob  # pylint: disable=g-import-not-at-top

  ref_root = os.fspath(refs_dir)
  if not os.path.isdir(ref_root):
    return []
  rows: list[list[str]] = []
  seen: set[tuple[str, str, str]] = set()
  for md_path in sorted(glob.glob(os.path.join(ref_root, "*.md"))):
    if os.path.basename(md_path).lower() == "index.md":
      continue
    try:
      with open(md_path, encoding="utf-8", errors="ignore") as fp:
        text = fp.read()
    except OSError:
      continue
    if "|" not in text:
      continue
    for mod_raw, sig_raw, purp_raw in iter_api_table_rows(text.splitlines()):
      mod_clean = clean_str(_strip_inline_markdown(mod_raw), 96)
      sig_clean = clean_str(_strip_inline_markdown(sig_raw), 180)
      purp_clean = clean_str(purp_raw, 220)
      if not mod_clean or not sig_clean or not purp_clean:
        continue
      layer, solver = infer_cst_layer_and_solver(
          mod_clean, sig_clean, purp_clean, md_path
      )
      ver = infer_cst_verified(purp_clean, sig_clean)
      key = ("cst", mod_clean, sig_clean)
      if key in seen:
        continue
      seen.add(key)
      rows.append(["cst", mod_clean, sig_clean, purp_clean, layer, solver, ver])
  return rows


def _default_catalog_path_str() -> str:
  """Fast `os.path` resolution of `cst_api_catalog.json.gz`."""
  here = os.path.dirname(os.path.abspath(__file__))
  p_abs = os.path.join(here, "cst_api_catalog.json.gz")
  if os.path.isfile(p_abs):
    return p_abs
  p_real = os.path.join(os.path.realpath(here), "cst_api_catalog.json.gz")
  if os.path.isfile(p_real):
    return p_real
  return p_abs


def _default_refs_dir_str(
    catalog_path: str | pathlib.Path | None = None,
) -> str:
  """Fast `os.path` resolution of the skill `references/` directory."""
  if catalog_path is not None:
    cat_dir = os.path.dirname(os.fspath(catalog_path))
    for cand in (
        os.path.join(os.path.dirname(cat_dir), "references"),
        os.path.join(cat_dir, "references"),
    ):
      if os.path.isdir(cand):
        return cand
  here = os.path.dirname(os.path.abspath(__file__))
  p_abs = os.path.join(os.path.dirname(here), "references")
  if os.path.isdir(p_abs):
    return p_abs
  p_real = os.path.join(os.path.dirname(os.path.realpath(here)), "references")
  if os.path.isdir(p_real):
    return p_real
  return p_abs


def default_catalog_path() -> pathlib.Path:
  """Resolves `cst_api_catalog.json.gz` from the skill directory."""
  import pathlib  # pylint: disable=g-import-not-at-top

  return pathlib.Path(_default_catalog_path_str())


def default_refs_dir(
    catalog_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
  """Resolves the skill `references/` directory relative to catalog or script."""
  import pathlib  # pylint: disable=g-import-not-at-top

  return pathlib.Path(_default_refs_dir_str(catalog_path))


def _normalize_catalog_rows(entries: list[list[str]]) -> list[list[str]]:
  """Ensures all catalog rows are 7-wide `[vendor, mod, sig, purp, layer, solver, verified]`."""
  out: list[list[str]] = []
  for r in entries:
    if len(r) >= 7 and r[4] and r[5] and r[6]:
      out.append([r[0], r[1], r[2], r[3], r[4], r[5], r[6]])
    elif len(r) >= 6 and r[4] and r[5]:
      ver = r[6] if (len(r) >= 7 and r[6]) else infer_cst_verified(r[3], r[2])
      out.append([r[0], r[1], r[2], r[3], r[4], r[5], ver])
    elif len(r) >= 4:
      lyr, slv = infer_cst_layer_and_solver(r[1], r[2], r[3])
      ver = infer_cst_verified(r[3], r[2])
      out.append([r[0], r[1], r[2], r[3], lyr, slv, ver])
  return out


def _recompute_counts(
    entries: Sequence[Sequence[str]],
) -> tuple[dict[str, int], dict[str, int], dict[str, int], dict[str, int]]:
  """Computes `(counts_by_vendor, counts_by_layer, counts_by_solver, counts_by_verified)`."""
  by_vendor: dict[str, int] = {}
  by_layer: dict[str, int] = {}
  by_solver: dict[str, int] = {}
  by_verified: dict[str, int] = {}
  for r in entries:
    if len(r) >= 4:
      by_vendor[r[0]] = by_vendor.get(r[0], 0) + 1
    if len(r) >= 6:
      if r[4]:
        by_layer[r[4]] = by_layer.get(r[4], 0) + 1
      if r[5]:
        by_solver[r[5]] = by_solver.get(r[5], 0) + 1
    if len(r) >= 7 and r[6]:
      ver = r[6]
    else:
      ver = infer_cst_verified(
          r[3] if len(r) > 3 else "", r[2] if len(r) > 2 else ""
      )
    if ver:
      by_verified[ver] = by_verified.get(ver, 0) + 1
  return (
      dict(sorted(by_vendor.items())),
      dict(sorted(by_layer.items())),
      dict(sorted(by_solver.items())),
      dict(sorted(by_verified.items())),
  )


def _refs_manifest_matches(loaded: Mapping[str, Any], refs_root: str) -> bool:
  """Returns True if `refs_root/*.md` filenames and sizes match `refs_manifest`."""
  manifest = loaded.get("refs_manifest")
  if not isinstance(manifest, list):
    return False
  try:
    current: list[list[Any]] = []
    with os.scandir(refs_root) as it:
      for entry in it:
        if entry.name.endswith(".md"):
          st = entry.stat()
          if (st.st_mode & 0o170000) == 0o100000:
            current.append([entry.name, st.st_size])
    if len(current) != len(manifest):
      return False
    current.sort(key=lambda x: x[0])
    return current == manifest
  except OSError:
    return False


def _callable_stem(sig: str) -> str:
  """Extracts the lowercase callable stem from a signature string."""
  s = sig.strip()
  for pfx in (
      "class ",
      "property ",
      "classmethod ",
      "staticmethod ",
      "static ",
      "async ",
      "With ",
  ):
    if s.startswith(pfx):
      s = s[len(pfx) :].strip()
  if s.endswith("... End With"):
    s = s[: -len("... End With")].strip()
  return re.split(r"[\(\[\s<:]", s, maxsplit=1)[0].strip().lower()


def _overlay_reference_rows(
    data: dict[str, Any], refs_dir: str | pathlib.Path
) -> None:
  """Overlays new API-table rows from `refs_dir` not already in `data`."""
  import glob  # pylint: disable=g-import-not-at-top

  ref_root = os.fspath(refs_dir)
  if not os.path.isdir(ref_root):
    return
  entries: list[list[str]] = data.get("entries", [])
  existing_sigs: set[str] = {r[2] for r in entries if len(r) >= 3}
  existing_keys: set[tuple[str, str]] = {
      (r[1].lower(), _callable_stem(r[2])) for r in entries if len(r) >= 3
  }
  added_rows: list[list[str]] = []

  for md_path in sorted(glob.glob(os.path.join(ref_root, "*.md"))):
    if os.path.basename(md_path).lower() == "index.md":
      continue
    try:
      with open(md_path, encoding="utf-8", errors="ignore") as fp:
        text = fp.read()
    except OSError:
      continue
    if "|" not in text:
      continue
    for mod_raw, sig_raw, purp_raw in iter_api_table_rows(text.splitlines()):
      sig_clean = clean_str(_strip_inline_markdown(sig_raw), 180)
      if not sig_clean or sig_clean in existing_sigs:
        continue
      mod_clean = clean_str(_strip_inline_markdown(mod_raw), 96)
      stem_key = (mod_clean.lower(), _callable_stem(sig_clean))
      if not mod_clean or stem_key in existing_keys:
        continue
      purp_clean = clean_str(purp_raw, 220)
      if not purp_clean:
        continue
      layer, solver = infer_cst_layer_and_solver(
          mod_clean, sig_clean, purp_clean, md_path
      )
      ver = infer_cst_verified(purp_clean, sig_clean)
      existing_sigs.add(sig_clean)
      existing_keys.add(stem_key)
      added_rows.append(
          ["cst", mod_clean, sig_clean, purp_clean, layer, solver, ver]
      )

  if added_rows:
    entries.extend(added_rows)
    data["total_entries"] = len(entries)
    by_v, by_l, by_s, by_ver = _recompute_counts(entries)
    data["counts_by_vendor"] = by_v
    data["counts_by_layer"] = by_l
    data["counts_by_solver"] = by_s
    data["counts_by_verified"] = by_ver


def load_catalog(
    catalog_path: str | pathlib.Path | None = None,
    *,
    refs_dir: str | pathlib.Path | None = None,
    _skip_index: bool = False,
) -> dict[str, Any]:
  """Loads and caches the CST catalog with live `references/*.md` overlay."""
  global _CACHED_CATALOG
  if _CACHED_CATALOG is None:
    _CACHE.clear()
    _CORE._RUNTIME_INDEX_CACHE.clear()  # pylint: disable=protected-access

  if catalog_path is not None:
    cat_resolved = os.fspath(catalog_path)
  else:
    cat_resolved = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "cst_api_catalog.json.gz",
    )
  refs_key = os.fspath(refs_dir) if refs_dir is not None else "<default>"
  cache_key = (cat_resolved, refs_key)
  if cache_key in _CACHE:
    return _CACHE[cache_key]

  raw: bytes | None = None
  try:
    with open(cat_resolved, "rb") as fp:
      raw = fp.read()
  except OSError:
    if catalog_path is None:
      cat_resolved = _default_catalog_path_str()
      cache_key = (cat_resolved, refs_key)
      if cache_key in _CACHE:
        return _CACHE[cache_key]
      try:
        with open(cat_resolved, "rb") as fp:
          raw = fp.read()
      except OSError:
        raw = None

  if raw is not None:
    if raw[:2] == b"\x1f\x8b":
      raw = zlib.decompress(raw, zlib.MAX_WBITS | 32)
    if _skip_index:
      idx_pos = raw.find(b',"index":{')
      if idx_pos > 0:
        raw = raw[:idx_pos] + b"}"
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
      gc.disable()
    try:
      loaded: dict[str, Any] = json.loads(raw)
    finally:
      if gc_was_enabled:
        gc.enable()

    entries = loaded.get("entries", [])
    if entries and (
        len(entries[0]) < 7
        or not entries[0][4]
        or not entries[0][5]
        or not entries[0][6]
    ):
      entries = _normalize_catalog_rows(entries)
      loaded["entries"] = entries
      by_v, by_l, by_s, by_ver = _recompute_counts(entries)
      loaded["counts_by_vendor"] = by_v
      loaded["counts_by_layer"] = by_l
      loaded["counts_by_solver"] = by_s
      loaded["counts_by_verified"] = by_ver
    elif (
        "counts_by_layer" not in loaded
        or "counts_by_solver" not in loaded
        or "counts_by_verified" not in loaded
    ):
      by_v, by_l, by_s, by_ver = _recompute_counts(entries)
      loaded.setdefault("counts_by_vendor", by_v)
      loaded.setdefault("counts_by_layer", by_l)
      loaded.setdefault("counts_by_solver", by_s)
      loaded.setdefault("counts_by_verified", by_ver)

    if (
        refs_dir is not None
        or catalog_path is not None
        or "refs_manifest" not in loaded
    ):
      refs_resolved = (
          os.fspath(refs_dir)
          if refs_dir is not None
          else _default_refs_dir_str(catalog_path)
      )
      if not _refs_manifest_matches(loaded, refs_resolved) and os.path.isdir(
          refs_resolved
      ):
        _overlay_reference_rows(loaded, refs_resolved)

    if not _skip_index:
      _CACHE[cache_key] = loaded
      _CACHED_CATALOG = loaded
    return loaded

  refs_resolved = (
      os.fspath(refs_dir)
      if refs_dir is not None
      else _default_refs_dir_str(catalog_path)
  )

  # Fallback: pure Markdown parsing when cst_api_catalog.json.gz is absent.
  if os.path.isdir(refs_resolved):
    import glob  # pylint: disable=g-import-not-at-top

    md_rows = parse_reference_tables(refs_resolved)
    if md_rows or glob.glob(os.path.join(refs_resolved, "*.md")):
      md_rows.sort(key=lambda r: (r[0], r[1], r[2]))
      by_v, by_l, by_s, by_ver = _recompute_counts(md_rows)
      fallback_data: dict[str, Any] = {
          "schema_version": SCHEMA_VERSION,
          "columns": list(EXPECTED_COLUMNS),
          "total_entries": len(md_rows),
          "counts_by_vendor": by_v,
          "counts_by_layer": by_l,
          "counts_by_solver": by_s,
          "counts_by_verified": by_ver,
          "entries": md_rows,
          "source": "markdown_fallback",
      }
      _CACHE[cache_key] = fallback_data
      _CACHED_CATALOG = fallback_data
      return fallback_data

  raise FileNotFoundError(
      f"Neither catalog {cat_resolved!r} nor references directory"
      f" {refs_resolved!r} was found."
  )


def _row_layer(row: Sequence[str]) -> str:
  if len(row) >= 6 and row[4]:
    return row[4]
  return infer_cst_layer(row[1], row[2], row[3] if len(row) > 3 else "")


def _row_solver(row: Sequence[str]) -> str:
  if len(row) >= 6 and row[5]:
    return row[5]
  lyr = _row_layer(row)
  return infer_cst_solver(lyr, row[1], row[2], row[3] if len(row) > 3 else "")


def _row_verified(row: Sequence[str]) -> str:
  if len(row) >= 7 and row[6]:
    return row[6]
  return infer_cst_verified(
      row[3] if len(row) > 3 else "", row[2] if len(row) > 2 else ""
  )


def _row_to_dict(row: Sequence[str]) -> dict[str, str]:
  lyr = _row_layer(row)
  slv = _row_solver(row)
  ver = _row_verified(row)
  return {
      "vendor": row[0],
      "module": row[1],
      "signature": row[2],
      "purpose": row[3],
      "layer": lyr,
      "solver": slv,
      "verified": ver,
  }


def _suggest_broadened_regex(query: str) -> str:
  """Suggests a broadened regex when a search returns 0 matches."""
  tokens = [
      t
      for t in re.findall(r"[A-Za-z0-9_]{3,}", query or "")
      if t.lower() not in _STOPWORDS
  ]
  if not tokens:
    return "cst\\.interface|DiscretePort|idemmp_fitting"
  return "|".join(dict.fromkeys(tokens[:4]))


def format_markdown_table(result: Mapping[str, Any]) -> str:
  """Formats `search_cst_api()` output as a 3-column Markdown table."""
  if not result.get("ok"):
    err = result.get("error", {})
    if isinstance(err, dict):
      return f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}"
    return f"ERROR: {err}"
  matches = result.get("matches", [])
  match_count = result.get("match_count", 0)
  lines = [
      (
          "# CST Studio Suite API Search Results"
          f" ({result.get('returned_count', 0)} of {match_count} matches;"
          f" catalog size: {result.get('total_catalog_entries', 0)})"
      ),
      "",
  ]
  if match_count == 0:
    suggested = result.get("suggested_regex") or _suggest_broadened_regex(
        str(result.get("query", ""))
    )
    lines.append(
        "No matching CST Studio Suite API entries found (0 matches). Try a"
        f' broader regex such as: `--search "{suggested}"`'
    )
    return "\n".join(lines)

  lines.extend([
      "| Calling Language / Module | Method Signature | Purpose |",
      "| :--- | :--- | :--- |",
  ])
  for m in matches:
    tag = (
        f"[{m['layer']}/{m['solver']}]"
        if m.get("layer")
        else f"[{m['vendor']}]"
    )
    mod_col = f"{tag} {m['module']}"
    lines.append(f"| `{mod_col}` | `{m['signature']}` | {m['purpose']} |")
  return "\n".join(lines)


def _normalize_row_7(
    row: Sequence[str],
) -> tuple[str, str, str, str, str, str, str]:
  return (
      row[0],
      row[1],
      row[2],
      row[3],
      _row_layer(row),
      _row_solver(row),
      _row_verified(row),
  )


def search_cst_api(
    query: str = "",
    *,
    layer: str | None = "",
    solver: str | None = "",
    verified: str | None = "",
    module: str | None = "",
    kind: str | None = "",
    limit: int = 15,
    include_members: bool = False,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | pathlib.Path | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Searches the CST Studio Suite API catalog via unified `search_core.search`."""
  if isinstance(limit, bool) or int(limit) <= 0:
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": f"--limit must be a positive integer (got {limit!r}).",
        },
        "matches": [],
    }
  if (layer or "").strip().lower() == "all":
    layer = ""
  if (solver or "").strip().lower() == "all":
    solver = ""
  pre = _CORE.resolve_filters(
      scope_vendor="cst",
      layer=layer,
      solver=solver,
      verified=verified,
      module=module,
      kind=kind,
      flag_prefix="--",
  )
  if pre.error is not None:
    return pre.error

  data: Mapping[str, Any] = (
      catalog
      if catalog is not None
      else load_catalog(catalog_path, refs_dir=refs_dir)
  )
  res = _CORE.search(
      query,
      data,
      scope_vendor="cst",
      layer=layer,
      solver=solver,
      verified=verified,
      module=module,
      kind=kind,
      limit=int(limit),
      clamp_limit=True,
      flag_prefix="--",
      include_members=include_members,
      include_markdown=False,
      include_verified_field=True,
      row_normalizer=_normalize_row_7,
  )
  if res.get("ok"):
    res["layer_filter"] = res["layer"]
    res["solver_filter"] = res["solver"]
    res["verified_filter"] = res["verified"]
    res["module_filter"] = res["module"]
    res["markdown_table"] = format_markdown_table(res)
  return res


_CLI_EXE_SUFFIX_RE = re.compile(r"\.(?:exe|bat|sh|cmd)$", re.IGNORECASE)


def _enrich_mcp_result(match: Mapping[str, Any]) -> dict[str, Any]:
  """Adds MCP `name`/`symbol`/`summary` aliases onto one 7-column match dict."""
  sig = str(match.get("signature", ""))
  head, _, _ = _CORE.extract_callable_names(sig)
  clean_head = _CLI_EXE_SUFFIX_RE.sub("", head)
  if match.get("layer") in ("cli", "idem_cli") or "." not in clean_head:
    sym = clean_head
  else:
    sym = clean_head.rsplit(".", 1)[-1]
  out = dict(match)
  out["name"] = head or sig
  out["symbol"] = sym or head or sig
  out["summary"] = str(match.get("purpose", ""))
  return out


def search_catalog(
    query: str = "",
    *,
    layer: str | None = "",
    solver: str | None = "",
    verified: str | None = "",
    module: str | None = "",
    kind: str | None = "",
    limit: int = 15,
    include_members: bool = False,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | pathlib.Path | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """MCP-compatible catalog search returning both 7-key `matches` and `results`."""
  res = search_cst_api(
      query,
      layer=layer,
      solver=solver,
      verified=verified,
      module=module,
      kind=kind,
      limit=limit,
      include_members=include_members,
      catalog=catalog,
      catalog_path=catalog_path,
      refs_dir=refs_dir,
  )
  res["results"] = [_enrich_mcp_result(m) for m in res.get("matches", [])]
  return res


query_catalog = search_catalog


def get_api_detail(
    ids: str | Sequence[str],
    *,
    refs_dir: str | pathlib.Path | None = None,
    max_members: int = 200,
    catalog_path: str | pathlib.Path | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated CST catalog records via `search_core`."""
  try:
    data: Mapping[str, Any] = (
        catalog
        if catalog is not None
        else load_catalog(catalog_path, refs_dir=refs_dir)
    )
  except FileNotFoundError as exc:
    return {
        "ok": False,
        "error": {"code": "NOT_FOUND", "message": str(exc)},
        "items": [],
        "count": 0,
        "not_found_ids": [],
    }
  return _CORE.get_api_detail(
      ids,
      catalog=data,
      vendor="cst",
      refs_dir=refs_dir if refs_dir is not None else default_refs_dir(),
      max_members=max_members,
  )


_KNOWN_CLI_FLAGS: frozenset[str] = frozenset({
    "--search",
    "-s",
    "--layer",
    "-l",
    "--solver",
    "--verified",
    "--module",
    "-m",
    "--kind",
    "--limit",
    "-n",
    "--stats",
    "--json",
    "--catalog",
    "--refs-dir",
    "--help",
    "-h",
})

_VALUE_TAKING_FLAGS: frozenset[str] = frozenset({
    "--search",
    "-s",
    "--layer",
    "-l",
    "--solver",
    "--verified",
    "--module",
    "-m",
    "--kind",
    "--limit",
    "-n",
    "--catalog",
    "--refs-dir",
})


def _normalize_argv(argv: Sequence[str]) -> list[str]:
  """Rewrites `--search -r` or `--search --hide` to `--search=...`."""
  norm: list[str] = []
  i = 0
  n = len(argv)
  while i < n:
    tok = argv[i]
    if (
        tok in _VALUE_TAKING_FLAGS
        and i + 1 < n
        and argv[i + 1].startswith("-")
        and (
            argv[i + 1].split("=", 1)[0] not in _KNOWN_CLI_FLAGS
            or tok in ("--search", "-s")
        )
    ):
      norm.append(f"{tok}={argv[i + 1]}")
      i += 2
      continue
    norm.append(tok)
    i += 1
  return norm


class _FastArgs:
  """Lightweight CLI namespace avoiding `argparse` import on standard queries."""

  __slots__ = (
      "positional_query",
      "search",
      "layer",
      "solver",
      "verified",
      "module",
      "limit",
      "json",
      "stats",
      "catalog",
      "refs_dir",
  )

  def __init__(self) -> None:
    self.positional_query = ""
    self.search = ""
    self.layer = ""
    self.solver = ""
    self.verified = ""
    self.module = ""
    self.limit = 15
    self.json = False
    self.stats = False
    self.catalog: str | None = None
    self.refs_dir: str | None = None


def _try_fast_parse_args(argv: Sequence[str]) -> _FastArgs | None:
  """Parses common CLI flags without importing `argparse`; returns None on fallback."""
  out = _FastArgs()
  pos_seen = False
  i = 0
  n = len(argv)
  while i < n:
    tok = argv[i]
    if tok in ("-h", "--help"):
      return None
    if tok == "--json":
      out.json = True
      i += 1
      continue
    if tok == "--stats":
      out.stats = True
      i += 1
      continue
    if "=" in tok and tok.startswith("-"):
      flag, val = tok.split("=", 1)
      if flag not in _VALUE_TAKING_FLAGS:
        return None
      i += 1
    elif tok in _VALUE_TAKING_FLAGS:
      if i + 1 >= n:
        return None
      flag = tok
      val = argv[i + 1]
      i += 2
    elif not tok.startswith("-") and not pos_seen:
      out.positional_query = tok
      pos_seen = True
      i += 1
      continue
    else:
      return None

    if flag in ("--search", "-s"):
      out.search = val
    elif flag in ("--layer", "-l"):
      out.layer = val
    elif flag == "--solver":
      out.solver = val
    elif flag == "--verified":
      out.verified = val
    elif flag in ("--module", "-m"):
      out.module = val
    elif flag in ("--limit", "-n"):
      try:
        out.limit = int(val)
      except ValueError:
        return None
    elif flag == "--catalog":
      out.catalog = val
    elif flag == "--refs-dir":
      out.refs_dir = val
    else:
      return None
  return out


def build_arg_parser() -> argparse.ArgumentParser:
  """Builds the CLI argument parser for `query_cst_api.py`."""
  import argparse  # pylint: disable=g-import-not-at-top

  parser = argparse.ArgumentParser(
      description=(
          "Query the CST Studio Suite API catalog across 12 layers, 9 solvers,"
          " and evidence-backed verified status."
      )
  )
  parser.add_argument(
      "positional_query",
      nargs="?",
      default="",
      help=argparse.SUPPRESS,
  )
  parser.add_argument(
      "--search",
      "-s",
      default="",
      help="Search pattern (literal, regex, or natural-language keywords).",
  )
  parser.add_argument(
      "--layer",
      "-l",
      default="",
      help=("Filter by API layer (" + ", ".join(VALID_LAYERS) + ")."),
  )
  parser.add_argument(
      "--solver",
      default="",
      help=("Filter by solver (" + ", ".join(VALID_SOLVERS) + ")."),
  )
  parser.add_argument(
      "--verified",
      default="",
      help=(
          "Filter by verification status ("
          + ", ".join(VALID_VERIFIED_VALUES)
          + ")."
      ),
  )
  parser.add_argument(
      "--module",
      "-m",
      default="",
      help="Case-insensitive substring filter on the module column.",
  )
  parser.add_argument(
      "--kind",
      default="",
      help="Filter entry kind: api, doc, or all.",
  )
  parser.add_argument(
      "--limit",
      "-n",
      type=int,
      default=15,
      help="Maximum number of results to display (default: 15).",
  )
  parser.add_argument(
      "--json",
      action="store_true",
      help="Emit JSON response.",
  )
  parser.add_argument(
      "--stats",
      action="store_true",
      help="Emit catalog statistics by vendor, layer, solver, and verified.",
  )
  parser.add_argument(
      "--catalog",
      default=None,
      help="Optional override path to cst_api_catalog.json.gz.",
  )
  parser.add_argument(
      "--refs-dir",
      default=None,
      help="Optional override path to references/ directory.",
  )
  return parser


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entry point for `query_cst_api.py`."""
  raw_argv = _normalize_argv(list(sys.argv[1:] if argv is None else argv))
  fast_args = _try_fast_parse_args(raw_argv)
  args: Any = (
      fast_args
      if fast_args is not None
      else build_arg_parser().parse_args(raw_argv)
  )
  search_str = args.search or args.positional_query

  try:
    if args.stats and not search_str and not args.module:
      data = load_catalog(
          args.catalog, refs_dir=args.refs_dir, _skip_index=True
      )
      entries = data.get("entries", [])
      if (
          "counts_by_vendor" in data
          and "counts_by_layer" in data
          and "counts_by_solver" in data
          and "counts_by_verified" in data
      ):
        counts_by_vendor = dict(data["counts_by_vendor"])
        counts_by_layer = dict(data["counts_by_layer"])
        counts_by_solver = dict(data["counts_by_solver"])
        counts_by_verified = dict(data["counts_by_verified"])
      else:
        by_v, by_l, by_s, by_ver = _recompute_counts(entries)
        counts_by_vendor = dict(data.get("counts_by_vendor", by_v))
        counts_by_layer = dict(data.get("counts_by_layer", by_l))
        counts_by_solver = dict(data.get("counts_by_solver", by_s))
        counts_by_verified = dict(data.get("counts_by_verified", by_ver))

      layer_norm = normalize_layer(args.layer)
      solver_norm = normalize_solver(args.solver)
      verified_norm = normalize_verified(args.verified)
      if layer_norm and layer_norm not in VALID_LAYERS:
        err_res = {
            "ok": False,
            "error": {
                "code": "INVALID_ARGUMENT",
                "message": (
                    f"Unknown layer {args.layer!r}; choose from:"
                    f" {', '.join(VALID_LAYERS)}."
                ),
            },
        }
        if args.json:
          print(json.dumps(err_res, indent=2))
        else:
          print(format_markdown_table(err_res))
        return 1
      if solver_norm and solver_norm not in VALID_SOLVERS:
        err_res = {
            "ok": False,
            "error": {
                "code": "INVALID_ARGUMENT",
                "message": (
                    f"Unknown solver {args.solver!r}; choose from:"
                    f" {', '.join(VALID_SOLVERS)}."
                ),
            },
        }
        if args.json:
          print(json.dumps(err_res, indent=2))
        else:
          print(format_markdown_table(err_res))
        return 1
      if verified_norm and verified_norm not in VALID_VERIFIED_VALUES:
        err_res = {
            "ok": False,
            "error": {
                "code": "INVALID_ARGUMENT",
                "message": (
                    f"Unknown verified value {args.verified!r}; choose from:"
                    f" {', '.join(VALID_VERIFIED_VALUES)}."
                ),
            },
        }
        if args.json:
          print(json.dumps(err_res, indent=2))
        else:
          print(format_markdown_table(err_res))
        return 1

      if layer_norm or solver_norm or verified_norm:
        filtered = [
            r
            for r in entries
            if (not layer_norm or _row_layer(r) == layer_norm)
            and (not solver_norm or _row_solver(r) == solver_norm)
            and (not verified_norm or _row_verified(r) == verified_norm)
        ]
        by_v, by_l, by_s, by_ver = _recompute_counts(filtered)
        total_out = len(filtered)
      else:
        by_v, by_l, by_s, by_ver = (
            counts_by_vendor,
            counts_by_layer,
            counts_by_solver,
            counts_by_verified,
        )
        total_out = data.get("total_entries", len(entries))

      stats_payload: dict[str, Any] = {
          "ok": True,
          "schema_version": data.get("schema_version", SCHEMA_VERSION),
          "total_entries": total_out,
          "counts_by_vendor": by_v,
          "counts_by_layer": by_l,
          "counts_by_solver": by_s,
          "counts_by_verified": by_ver,
      }
      if layer_norm:
        stats_payload["layer"] = layer_norm
      if solver_norm:
        stats_payload["solver"] = solver_norm
      if verified_norm:
        stats_payload["verified"] = verified_norm
      if args.json:
        print(json.dumps(stats_payload, indent=2))
      else:
        print(
            "CST Studio Suite API Catalog (schema"
            f" {stats_payload['schema_version']}):"
            f" {stats_payload['total_entries']} entries"
        )
        print("  By layer   :", json.dumps(stats_payload["counts_by_layer"]))
        print("  By solver  :", json.dumps(stats_payload["counts_by_solver"]))
        print("  By verified:", json.dumps(stats_payload["counts_by_verified"]))
      return 0

    res = search_cst_api(
        search_str,
        layer=args.layer,
        solver=args.solver,
        verified=args.verified,
        module=args.module,
        kind=getattr(args, "kind", ""),
        limit=args.limit,
        catalog_path=args.catalog,
        refs_dir=args.refs_dir,
    )
  except FileNotFoundError as exc:
    err_res = {
        "ok": False,
        "error": {"code": "NOT_FOUND", "message": str(exc)},
        "matches": [],
    }
    if args.json:
      print(json.dumps(err_res, indent=2))
    else:
      print(format_markdown_table(err_res), file=sys.stderr)
    return 1

  if args.json:
    print(json.dumps(res, indent=2))
  else:
    print(format_markdown_table(res))
  return 0 if res.get("ok") else 1


if __name__ == "__main__":
  _rc = main()
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(_rc)
