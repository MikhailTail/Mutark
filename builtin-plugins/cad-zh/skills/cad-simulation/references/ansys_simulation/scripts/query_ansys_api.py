#!/usr/bin/env python3
"""Standalone zero-dependency CLI and library to query the Ansys API catalog.

Provides fast (<0.25 s cold CLI, <5 ms cached) search across 20,600+ Ansys API
methods, properties, COM commands, SIwave script commands, .NET EDB methods,
batch CLI flags, and MCP tools across all 7 Ansys automation layers (`pyaedt`,
`pyedb`, `dotnet_edb`, `com`, `siwave_cmd`, `cli`, `mcp`) and 14 solvers.

Loads the prebuilt compressed catalog (`ansys_api_catalog.json.gz`), overlays
any newly added API-table rows from `../references/*.md` not yet in the catalog,
and falls back to pure Markdown reference parsing when the `.json.gz` file is
absent. Uses only the Python 3.9+ standard library so the skill directory works
standalone when copied anywhere.
"""

from __future__ import annotations

import gc
import glob
import html
import json
import os
import re
import sys
import types
import zlib

TYPE_CHECKING = False
if TYPE_CHECKING:
  from collections.abc import Iterable, Mapping, Sequence
  import pathlib
  from typing import Any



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

VALID_LAYERS: tuple[str, ...] = _CORE.ANSYS_LAYERS
VALID_SOLVERS: tuple[str, ...] = _CORE.ANSYS_SOLVERS
LAYER_ALIASES: dict[str, str] = dict(_CORE.ANSYS_LAYER_ALIASES)
LAYER_UMBRELLAS: dict[str, frozenset[str]] = dict(_CORE.ANSYS_LAYER_UMBRELLAS)
SOLVER_ALIASES: dict[str, str] = dict(_CORE.ANSYS_SOLVER_ALIASES)
CORE_EM_SOLVERS: frozenset[str] = _CORE.CORE_EM_SOLVERS
NON_CORE_SOLVER_TOKENS: frozenset[str] = _CORE.NON_CORE_SOLVER_TOKENS


def _fold_filter(value: str) -> str:
  return (value or "").strip().lower().replace("-", "_").replace(" ", "_")


def normalize_layer(layer: str) -> str:
  """Maps a user layer filter or alias to its canonical (or umbrella) name."""
  return _CORE.normalize_vendor_layer("ansys", layer)


def normalize_solver(solver: str) -> str:
  """Maps a user solver filter or alias to its canonical name."""
  return _CORE.normalize_vendor_solver("ansys", solver)


def layer_filter_set(layer_norm: str) -> frozenset[str]:
  """Returns the concrete layers accepted by a normalized layer filter."""
  if not layer_norm:
    return frozenset()
  return LAYER_UMBRELLAS.get(layer_norm, frozenset({layer_norm}))


_CACHE: dict[tuple[str, str], dict[str, Any]] = {}

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uffef]"
)
_DEID_RE = re.compile(
    r"(/usr/local/[g]oogle/home/\S*|My["
    r" ]Drive\b|C:[\\]Users[\\][^\\\s]+|\bG[6]51-\d+)",
    re.IGNORECASE,
)
_BARE_RETURN_TYPE_RE = re.compile(
    r"^(?:ansys\.|pyedb\.)[\w.]+(?:\s+or\s+\w+)?$"
)
_API_HEADER_FIRST = re.compile(r"^(calling\s+)?language\b", re.IGNORECASE)
_API_HEADER_LAST = re.compile(r"^purpose\b", re.IGNORECASE)
_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_SINGLE_CODE_SPAN = re.compile(r"^`([^`]*)`$")
_PY_KWARGS = re.compile(r"(?:(?<=\()|(?<=,\s))\*\*[A-Za-z_]\w*")
_STOPWORDS: frozenset[str] = frozenset(_CORE.STOPWORDS)


def clean_str(s: str, max_len: int = 220) -> str:
  """Normalizes one catalog cell to single-line ASCII without table pipes."""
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


def normalize_py_signature(sig: str) -> str:
  """Collapses Sphinx-scraped spacing (`Hfss.

  wave_port ( a : int )`) cleanly.
  """
  s = html.unescape(sig).replace("\u2192", "->")
  s = re.sub(r"\s+#\s*$", "", s.strip())
  s = re.sub(r"(\w)\.\s+(?=\w)", r"\1.", s)
  s = re.sub(r"\s*\(\s*", "(", s)
  s = re.sub(r"\s*\)", ")", s)
  s = re.sub(r"\s*\[\s*", "[", s)
  s = re.sub(r"\s*\]", "]", s)
  s = re.sub(r"\s*,\s*", ", ", s)
  s = re.sub(r"(?<!:)\s*:\s*(?!:)", ": ", s)
  s = re.sub(r"\s*=\s*", " = ", s)
  s = re.sub(r"\s*->\s*", " -> ", s)
  s = re.sub(r"\*\*\s+", "**", s)
  s = re.sub(r"(?<![\w*])\*\s+(?=\w)", "*", s)
  s = re.sub(r"\(([A-Za-z_]\w*)\s+\(", r"\1(", s)
  return re.sub(r"\s+", " ", s).strip()


def ansys_vendor_for_layer(layer: str) -> str:
  """Maps an Ansys API layer token to its catalog vendor ('pyedb' or 'aedt')."""
  return "pyedb" if layer in ("pyedb", "dotnet_edb") else "aedt"


def infer_ansys_layer(
    module: str, signature: str = "", md_filename: str = ""
) -> str:
  """Infers canonical Ansys API layer from a reference-table module/signature."""
  mc = module.strip()
  ml = mc.lower()
  sl = signature.strip().lower()
  fl = os.path.basename(md_filename).lower()
  if mc.startswith("MCP") or ml.startswith("mcp"):
    return "mcp"
  if mc.startswith("Batch CLI") or ml.startswith("batch cli"):
    return "cli"
  if (
      mc.startswith("SIwave Script")
      or ml.startswith("siwave script")
      or sl.startswith("odoc.scr")
  ):
    return "siwave_cmd"
  if mc.startswith(".NET") or "ansys.ansoft.edb" in ml:
    return "dotnet_edb"
  if (
      mc.startswith("Python / COM")
      or "aedt native" in ml
      or any(
          sl.startswith(p)
          for p in (
              "odesktop.",
              "oproject.",
              "odesign.",
              "oeditor.",
              "omodule.",
              "odefinitionmanager.",
              "opadstackmanager.",
              "omaterialmanager.",
          )
      )
  ):
    return "com"
  if (
      "pyedb" in ml
      or "ansys.edb" in ml
      or "ansys.aedt.core.edb" in ml
      or fl.startswith("pyedb_")
  ):
    return "pyedb"
  return "pyaedt"


def infer_ansys_solver(layer: str, module: str, signature: str = "") -> str:
  """Infers canonical Ansys solver token from layer, module, and signature."""
  ml = module.strip().lower()
  sl = signature.strip().lower()
  if layer == "dotnet_edb":
    return "edb"
  if layer == "siwave_cmd":
    return "siwave"
  if layer == "pyedb":
    return "siwave" if ("siwave" in ml or "siwave" in sl) else "edb"
  if layer == "cli":
    if (
        "anstranslator" in ml
        or "edbtogds" in ml
        or sl.startswith(("anstranslator", "edbtogds"))
    ):
      return "edb"
    if "siwave" in ml or sl.startswith("siwave"):
      return "siwave"
    if "hfss 3d layout" in ml or "hfss 3d layout" in sl or "hfss3dlayout" in sl:
      return "hfss3dlayout"
    if "hfss/" in sl:
      return "hfss"
    return "common"
  if layer == "mcp":
    return "common"

  if any(
      k in ml
      for k in (
          "hfss3dlayout",
          "3d_layout",
          "3dlayout",
          "3d layout",
          "modeler_pcb",
          "layout_boundary",
          "oeditor layout",
      )
  ) or sl.startswith("hfss3dlayout."):
    return "hfss3dlayout"
  if "q2d" in ml or sl.startswith(("q2d.", "q2d(")):
    return "q2d"
  if (
      "q3d" in ml
      or "qextractor" in ml
      or "reducematrix" in ml
      or sl.startswith(("q3d.", "q3d("))
  ):
    return "q3d"
  if "maxwell" in ml or sl.startswith("maxwell"):
    return "maxwell"
  if any(
      k in ml
      for k in (
          ".circuit",
          "pyaedt circuit",
          "filtersolutions",
          "nexxim",
          "oeditor schematic",
          "compinstance",
      )
  ) or sl.startswith(("circuit.", "circuit(", "cir.")):
    return "circuit"
  if "icepak" in ml or sl.startswith("icepak"):
    return "icepak"
  if "emit" in ml or sl.startswith("emit"):
    return "emit"
  if (
      "twinbuilder" in ml
      or "simplorer" in ml
      or sl.startswith(("twinbuilder", "simplorer"))
  ):
    return "twinbuilder"
  if "mechanical" in ml or sl.startswith("mechanical"):
    return "mechanical"
  if "rmxprt" in ml or sl.startswith("rmxprt"):
    return "rmxprt"
  if "siwave" in ml or sl.startswith("siwave"):
    return "siwave"
  if "ansys.aedt.core.edb" in ml or sl.startswith("edb."):
    return "edb"
  if (
      any(
          k in ml
          for k in (
              ".hfss",
              "hfss_boundary",
              "farfield",
              "antenna",
              "sbr",
              "rcs",
              "doa",
              "frtm",
              "radfield",
          )
      )
      or sl.startswith(("hfss.", "hfss("))
      or (
          layer == "com"
          and "boundarysetup" in ml
          and any(
              k in sl
              for k in (
                  "waveport",
                  "lumpedport",
                  "floquetport",
                  "radiation",
                  "perfecte",
                  "perfecth",
                  "layeredimpedance",
                  "finiteconductivity",
                  "impedance",
                  "sbr",
                  "hybrid",
                  "autoopen",
                  "circuitport",
              )
          )
      )
  ):
    return "hfss"
  return "common"


def infer_ansys_layer_and_solver(
    module: str, signature: str = "", md_filename: str = ""
) -> tuple[str, str]:
  """Returns `(layer, solver)` for an Ansys API entry."""
  layer = infer_ansys_layer(module, signature, md_filename)
  solver = infer_ansys_solver(layer, module, signature)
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
  s = _PY_KWARGS.sub(lambda m: "\x00" + m.group(0)[2:], cell)
  s = s.replace("`", "").replace("**", "").replace("\x00", "**")
  return re.sub(r"\s+", " ", s).strip()


def _is_api_header(cells: Sequence[str]) -> bool:
  """Returns whether table header cells denote a 3-column API table."""
  return (
      len(cells) == 3
      and bool(_API_HEADER_FIRST.match(cells[0]))
      and bool(_API_HEADER_LAST.match(cells[2]))
  )


def _iter_api_table_rows(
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
  """Parses 3-column API tables from `references/*.md` into 6-column rows."""
  ref_root = os.fspath(refs_dir)
  if not os.path.isdir(ref_root):
    return []
  rows: list[list[str]] = []
  seen_norm: set[tuple[str, str]] = set()
  for md_path in sorted(glob.glob(os.path.join(ref_root, "*.md"))):
    try:
      with open(md_path, encoding="utf-8", errors="ignore") as fp:
        lines = fp.read().splitlines()
    except OSError:
      continue
    for mod_raw, sig_raw, purp_raw in _iter_api_table_rows(lines):
      mod = re.sub(r"(\w)\.\s+(?=\w)", r"\1.", _strip_inline_markdown(mod_raw))
      sig = _strip_inline_markdown(sig_raw)
      if _BARE_RETURN_TYPE_RE.match(sig):
        continue
      unbalanced = sig.count("(") != sig.count(")") or sig.count(
          "["
      ) != sig.count("]")
      if unbalanced:
        continue
      layer, solver = infer_ansys_layer_and_solver(mod, sig, md_path)
      vendor = ansys_vendor_for_layer(layer)
      mod_clean = clean_str(mod, 96)
      sig_clean = clean_str(sig, 180)
      purp_clean = (
          clean_str(purp_raw, 220)
          or "No description in the vendor documentation."
      )
      if not mod_clean or not sig_clean:
        continue
      norm_key = (
          vendor,
          clean_str(normalize_py_signature(sig_clean), 180).lower(),
      )
      if norm_key in seen_norm:
        continue
      seen_norm.add(norm_key)
      rows.append([vendor, mod_clean, sig_clean, purp_clean, layer, solver])
  return rows


def default_catalog_path() -> pathlib.Path:
  """Resolves `ansys_api_catalog.json.gz` across script and runfiles paths."""
  import pathlib  # pylint: disable=g-import-not-at-top

  candidates = [
      pathlib.Path(__file__).absolute().parent / "ansys_api_catalog.json.gz",
      pathlib.Path(__file__).resolve().parent / "ansys_api_catalog.json.gz",
  ]
  for cand in candidates:
    if cand.exists():
      return cand
  return candidates[0]


def default_refs_dir(
    catalog_path: str | pathlib.Path | None = None,
) -> pathlib.Path:
  """Resolves the skill `references/` directory relative to catalog or script."""
  import pathlib  # pylint: disable=g-import-not-at-top

  candidates: list[pathlib.Path] = []
  if catalog_path is not None:
    cat_p = pathlib.Path(os.fspath(catalog_path))
    candidates.extend([
        cat_p.parent.parent / "references",
        cat_p.parent / "references",
    ])
  candidates.extend([
      pathlib.Path(__file__).absolute().parent.parent / "references",
      pathlib.Path(__file__).resolve().parent.parent / "references",
  ])
  for cand in candidates:
    if cand.is_dir():
      return cand
  return candidates[0]


def _normalize_catalog_rows(entries: list[list[str]]) -> list[list[str]]:
  """Ensures all catalog rows are 6-wide `[vendor, mod, sig, purp, layer, solver]`."""
  out: list[list[str]] = []
  for r in entries:
    if len(r) >= 6:
      out.append([r[0], r[1], r[2], r[3], r[4], r[5]])
    elif len(r) >= 4:
      lyr, slv = infer_ansys_layer_and_solver(r[1], r[2])
      out.append([r[0], r[1], r[2], r[3], lyr, slv])
  return out


def _recompute_counts(
    entries: Sequence[Sequence[str]],
) -> tuple[dict[str, int], dict[str, int], dict[str, int]]:
  """Computes `(counts_by_vendor, counts_by_layer, counts_by_solver)`."""
  by_vendor: dict[str, int] = {}
  by_layer: dict[str, int] = {}
  by_solver: dict[str, int] = {}
  for r in entries:
    if len(r) >= 4:
      by_vendor[r[0]] = by_vendor.get(r[0], 0) + 1
    if len(r) >= 6:
      if r[4]:
        by_layer[r[4]] = by_layer.get(r[4], 0) + 1
      if r[5]:
        by_solver[r[5]] = by_solver.get(r[5], 0) + 1
  return (
      dict(sorted(by_vendor.items())),
      dict(sorted(by_layer.items())),
      dict(sorted(by_solver.items())),
  )


def _overlay_reference_rows(
    data: dict[str, Any], refs_dir: str | pathlib.Path
) -> None:
  """Overlays new API-table rows from `refs_dir` not already in `data`."""
  ref_root = os.fspath(refs_dir)
  if not os.path.isdir(ref_root):
    return
  entries: list[list[str]] = data.get("entries", [])
  existing_sigs: set[str] = {r[2] for r in entries if len(r) >= 3}
  existing_norm_lower: set[str] | None = None
  added_rows: list[list[str]] = []

  for md_path in sorted(glob.glob(os.path.join(ref_root, "*.md"))):
    try:
      with open(md_path, encoding="utf-8", errors="ignore") as fp:
        text = fp.read()
    except OSError:
      continue
    if "|" not in text:
      continue
    lines = text.splitlines()
    i = 0
    n = len(lines)
    while i < n:
      if (
          i + 1 < n
          and "|" in lines[i]
          and lines[i + 1].lstrip().startswith("|")
          and "---" in lines[i + 1]
          and _TABLE_SEP.match(lines[i + 1].strip())
      ):
        header = _split_table_row(lines[i])
        is_api = _is_api_header(header)
        j = i + 2
        while j < n:
          rline = lines[j]
          if "|" not in rline or not rline.strip():
            break
          if is_api:
            fast_parts = rline.replace("\\|", "/").strip().strip("|").split("|")
            if len(fast_parts) == 3:
              s_fast = fast_parts[1].replace("`", "").replace("**", "").strip()
              if len(s_fast) > 180:
                s_fast = s_fast[:177].rstrip() + "..."
              if s_fast in existing_sigs:
                j += 1
                continue
            cells = _split_table_row(rline)
            if len(cells) == 3 and all(cells):
              mod_raw, sig_raw, purp_raw = cells[0], cells[1], cells[2]
              mod = re.sub(
                  r"(\w)\.\s+(?=\w)", r"\1.", _strip_inline_markdown(mod_raw)
              )
              sig = _strip_inline_markdown(sig_raw)
              if _BARE_RETURN_TYPE_RE.match(sig):
                j += 1
                continue
              unbalanced = sig.count("(") != sig.count(")") or sig.count(
                  "["
              ) != sig.count("]")
              if unbalanced:
                j += 1
                continue
              sig_clean = clean_str(sig, 180)
              if not sig_clean or sig_clean in existing_sigs:
                j += 1
                continue
              norm_sig = clean_str(normalize_py_signature(sig_clean), 180)
              if norm_sig in existing_sigs:
                j += 1
                continue
              if existing_norm_lower is None:
                existing_norm_lower = {s.lower() for s in existing_sigs}
              norm_low = norm_sig.lower()
              if norm_low in existing_norm_lower:
                j += 1
                continue
              layer, solver = infer_ansys_layer_and_solver(
                  mod, sig_clean, md_path
              )
              vendor = ansys_vendor_for_layer(layer)
              mod_clean = clean_str(mod, 96)
              purp_clean = (
                  clean_str(purp_raw, 220)
                  or "No description in the vendor documentation."
              )
              if mod_clean:
                existing_sigs.add(sig_clean)
                existing_norm_lower.add(norm_low)
                added_rows.append(
                    [vendor, mod_clean, sig_clean, purp_clean, layer, solver]
                )
          j += 1
        i = j
        continue
      i += 1

  if added_rows:
    entries.extend(added_rows)
    data["total_entries"] = len(entries)
    by_v, by_l, by_s = _recompute_counts(entries)
    data["counts_by_vendor"] = by_v
    data["counts_by_layer"] = by_l
    data["counts_by_solver"] = by_s


def load_catalog(
    catalog_path: str | pathlib.Path | None = None,
    *,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Loads and caches the Ansys catalog with live `references/*.md` overlay.

  If `ansys_api_catalog.json.gz` does not exist on disk, falls back to building
  the catalog directly from `references/*.md`.

  Args:
    catalog_path: Optional override path to `ansys_api_catalog.json.gz`.
    refs_dir: Optional override path to `references/` directory.

  Returns:
    Loaded Schema 1.2 catalog dictionary.

  Raises:
    FileNotFoundError: When neither the catalog file nor `references/*.md`
      exists.
  """
  cat_resolved = (
      os.fspath(catalog_path)
      if catalog_path is not None
      else os.fspath(default_catalog_path())
  )
  refs_resolved = (
      os.fspath(refs_dir)
      if refs_dir is not None
      else os.fspath(default_refs_dir(catalog_path))
  )
  cache_key = (cat_resolved, refs_resolved)
  if cache_key in _CACHE:
    return _CACHE[cache_key]

  if os.path.isfile(cat_resolved):
    with open(cat_resolved, "rb") as fp:
      raw = fp.read()
    if raw[:2] == b"\x1f\x8b":
      raw = zlib.decompress(raw, zlib.MAX_WBITS | 32)
    gc_was_enabled = gc.isenabled()
    if gc_was_enabled:
      gc.disable()
    try:
      loaded: dict[str, Any] = json.loads(raw)
    finally:
      if gc_was_enabled:
        gc.enable()

    entries = loaded.get("entries", [])
    if entries and len(entries[0]) < 6:
      entries = _normalize_catalog_rows(entries)
      loaded["entries"] = entries
      by_v, by_l, by_s = _recompute_counts(entries)
      loaded["counts_by_vendor"] = by_v
      loaded["counts_by_layer"] = by_l
      loaded["counts_by_solver"] = by_s
    elif "counts_by_layer" not in loaded or "counts_by_solver" not in loaded:
      by_v, by_l, by_s = _recompute_counts(entries)
      loaded.setdefault("counts_by_vendor", by_v)
      loaded.setdefault("counts_by_layer", by_l)
      loaded.setdefault("counts_by_solver", by_s)

    if os.path.isdir(refs_resolved):
      _overlay_reference_rows(loaded, refs_resolved)

    _CACHE[cache_key] = loaded
    return loaded

  # Fallback: pure Markdown parsing when ansys_api_catalog.json.gz is missing.
  if os.path.isdir(refs_resolved):
    md_rows = parse_reference_tables(refs_resolved)
    if md_rows or glob.glob(os.path.join(refs_resolved, "*.md")):
      md_rows.sort(key=lambda r: (r[0], r[1], r[2]))
      by_v, by_l, by_s = _recompute_counts(md_rows)
      fallback_data: dict[str, Any] = {
          "schema_version": "1.2",
          "columns": [
              "vendor",
              "module",
              "signature",
              "purpose",
              "layer",
              "solver",
          ],
          "total_entries": len(md_rows),
          "counts_by_vendor": by_v,
          "counts_by_layer": by_l,
          "counts_by_solver": by_s,
          "entries": md_rows,
          "source": "markdown_fallback",
      }
      _CACHE[cache_key] = fallback_data
      return fallback_data

  raise FileNotFoundError(
      f"Neither catalog {cat_resolved!r} nor references directory"
      f" {refs_resolved!r} was found."
  )


def _suggest_broadened_regex(query: str) -> str:
  """Returns a broadened regex suggestion when a query matches 0 rows."""
  return _CORE._suggest_regex(query)  # pylint: disable=protected-access


def _row_layer(row: Sequence[str]) -> str:
  if len(row) >= 5 and row[4]:
    return row[4]
  return infer_ansys_layer(
      row[1] if len(row) > 1 else "", row[2] if len(row) > 2 else ""
  )


def _row_solver(row: Sequence[str], layer: str = "") -> str:
  if len(row) >= 6 and row[5]:
    return row[5]
  lyr = layer or _row_layer(row)
  return infer_ansys_solver(
      lyr, row[1] if len(row) > 1 else "", row[2] if len(row) > 2 else ""
  )


def _normalize_row_7(
    row: Sequence[str],
) -> tuple[str, str, str, str, str, str, str]:
  r_lyr = _row_layer(row)
  r_slv = _row_solver(row, r_lyr)
  ver = row[6] if len(row) >= 7 else ""
  return (row[0], row[1], row[2], row[3], r_lyr, r_slv, ver)


def search_ansys_api(
    query: str = "",
    *,
    layer: str = "",
    solver: str = "",
    module: str = "",
    kind: str = "",
    limit: int = 25,
    include_members: bool = False,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Searches the Ansys API catalog via unified `search_core.search`."""
  if (
      isinstance(limit, bool)
      or not isinstance(limit, int)
      or limit <= 0
      or limit > 500
  ):
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": "limit must be between 1 and 500.",
        },
        "matches": [],
    }

  if catalog is not None:
    data = catalog
    if refs_dir is not None:
      _overlay_reference_rows(data, refs_dir)
  elif isinstance(catalog_path, dict):
    data = catalog_path
    if refs_dir is not None:
      _overlay_reference_rows(data, refs_dir)
  else:
    try:
      data = load_catalog(catalog_path, refs_dir=refs_dir)
    except FileNotFoundError as exc:
      return {
          "ok": False,
          "error": {
              "code": "NOT_FOUND",
              "message": str(exc),
          },
          "matches": [],
      }

  res = _CORE.search(
      query,
      data,
      scope_vendor="ansys",
      layer=layer,
      solver=solver,
      module=module,
      kind=kind,
      limit=limit,
      include_members=include_members,
      include_markdown=False,
      include_verified_field=False,
      row_normalizer=_normalize_row_7,
  )
  if res.get("ok"):
    res["markdown_table"] = format_markdown_table(res)
  return res


# Alias for callers expecting `search_catalog` naming.
search_catalog = search_ansys_api


def get_api_detail(
    ids: str | Sequence[str],
    *,
    refs_dir: str | pathlib.Path | None = None,
    max_members: int = 200,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated Ansys catalog records via `search_core`."""
  if catalog is not None:
    data: Mapping[str, Any] = catalog
  elif isinstance(catalog_path, dict):
    data = catalog_path
  else:
    try:
      data = load_catalog(catalog_path, refs_dir=refs_dir)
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
      vendor="ansys",
      refs_dir=refs_dir if refs_dir is not None else default_refs_dir(),
      max_members=max_members,
  )


def format_markdown_table(result: dict[str, Any]) -> str:
  """Formats `search_ansys_api()` output as a 3-column Markdown table."""
  if not result.get("ok"):
    err = result.get("error", {})
    return f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}"
  matches = result.get("matches", [])
  match_count = result.get("match_count", 0)
  lines = [
      (
          f"# Ansys API Search Results ({result.get('returned_count', 0)} of"
          f" {match_count} matches; catalog size:"
          f" {result.get('total_catalog_entries', 0)})"
      ),
      "",
  ]
  if match_count == 0:
    suggested = result.get("suggested_regex") or _suggest_broadened_regex(
        str(result.get("query", ""))
    )
    lines.append(
        "No matching Ansys API entries found (0 matches). Try a broader regex"
        f' such as: `--search "{suggested}"`'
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


_KNOWN_CLI_FLAGS: frozenset[str] = frozenset({
    "--search",
    "-s",
    "--layer",
    "-l",
    "--solver",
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
    "--module",
    "-m",
    "--kind",
    "--limit",
    "-n",
    "--catalog",
    "--refs-dir",
})


def _normalize_argv(argv: Sequence[str]) -> list[str]:
  """Rewrites `--search -batchsolve` to `--search=-batchsolve` for argparse."""
  norm: list[str] = []
  i = 0
  n = len(argv)
  while i < n:
    tok = argv[i]
    if (
        tok in _VALUE_TAKING_FLAGS
        and i + 1 < n
        and argv[i + 1].startswith("-")
        and argv[i + 1].split("=", 1)[0] not in _KNOWN_CLI_FLAGS
    ):
      norm.append(f"{tok}={argv[i + 1]}")
      i += 2
      continue
    norm.append(tok)
    i += 1
  return norm


def main(argv: Sequence[str] | None = None) -> int:
  import argparse  # pylint: disable=g-import-not-at-top

  parser = argparse.ArgumentParser(
      description=(
          "Search the Ansys API catalog across all 7 automation layers"
          " (pyaedt, pyedb, dotnet_edb, com, siwave_cmd, cli, mcp) and"
          " 14 solvers."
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
      help="Case-insensitive regex, glob, or keywords to search.",
  )
  parser.add_argument(
      "--layer",
      "-l",
      default="",
      help=(
          "Filter by Ansys layer: pyaedt, pyedb, dotnet_edb, com, siwave_cmd,"
          " cli, mcp."
      ),
  )
  parser.add_argument(
      "--solver",
      default="",
      help=(
          "Filter by Ansys solver: hfss, hfss3dlayout, q3d, q2d, maxwell,"
          " circuit, icepak, siwave, edb, emit, twinbuilder, mechanical,"
          " rmxprt, common."
      ),
  )
  parser.add_argument(
      "--module",
      "-m",
      default="",
      help="Case-insensitive substring filter on Calling Language / Module.",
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
      default=25,
      help="Maximum rows to return (1..500, default: 25).",
  )
  parser.add_argument(
      "--stats",
      action="store_true",
      help="Print total catalog entry counts by vendor, layer, and solver.",
  )
  parser.add_argument(
      "--json",
      action="store_true",
      help="Emit structured JSON output instead of a Markdown table.",
  )
  parser.add_argument(
      "--catalog",
      default="",
      help="Optional path override to ansys_api_catalog.json.gz.",
  )
  parser.add_argument(
      "--refs-dir",
      default="",
      help="Optional path override to the skill references/ directory.",
  )
  raw_argv = list(sys.argv[1:] if argv is None else argv)
  args = parser.parse_args(_normalize_argv(raw_argv))

  cat_path = args.catalog if args.catalog else None
  refs_path = args.refs_dir if args.refs_dir else None
  search_str = args.search or args.positional_query
  if args.stats and not search_str and not args.module:
    try:
      data = load_catalog(cat_path, refs_dir=refs_path)
    except FileNotFoundError as exc:
      err_res = {
          "ok": False,
          "error": {
              "code": "NOT_FOUND",
              "message": str(exc),
          },
      }
      if args.json:
        print(json.dumps(err_res, indent=2))
      else:
        print(format_markdown_table(err_res))
      return 1

    entries = data.get("entries", [])
    by_v, by_l, by_s = _recompute_counts(entries)
    counts_by_vendor = dict(data.get("counts_by_vendor", by_v))
    counts_by_layer = dict(data.get("counts_by_layer", by_l))
    counts_by_solver = dict(data.get("counts_by_solver", by_s))

    layer_norm = normalize_layer(args.layer)
    solver_norm = normalize_solver(args.solver)
    layer_set = layer_filter_set(layer_norm)
    if layer_norm and layer_norm not in (
        set(VALID_LAYERS) | set(counts_by_layer) | set(LAYER_UMBRELLAS)
    ):
      err_res = {
          "ok": False,
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": (
                  f"Unknown layer {args.layer!r}; choose from:"
                  f" {', '.join(sorted(set(VALID_LAYERS) | set(counts_by_layer)))}."
              ),
          },
      }
      if args.json:
        print(json.dumps(err_res, indent=2))
      else:
        print(format_markdown_table(err_res))
      return 1
    if solver_norm and solver_norm not in (
        set(VALID_SOLVERS) | set(counts_by_solver)
    ):
      err_res = {
          "ok": False,
          "error": {
              "code": "INVALID_ARGUMENT",
              "message": (
                  f"Unknown solver {args.solver!r}; choose from:"
                  f" {', '.join(sorted(set(VALID_SOLVERS) | set(counts_by_solver)))}."
              ),
          },
      }
      if args.json:
        print(json.dumps(err_res, indent=2))
      else:
        print(format_markdown_table(err_res))
      return 1

    if layer_norm or solver_norm:
      filtered = [
          r
          for r in entries
          if (not layer_norm or _row_layer(r) in layer_set)
          and (not solver_norm or _row_solver(r) == solver_norm)
      ]
      by_v, by_l, by_s = _recompute_counts(filtered)
      total_out = len(filtered)
    else:
      by_v, by_l, by_s = counts_by_vendor, counts_by_layer, counts_by_solver
      total_out = data.get("total_entries", len(entries))

    stats_out: dict[str, Any] = {
        "ok": True,
        "total_entries": total_out,
        "counts_by_vendor": by_v,
        "counts_by_layer": by_l,
        "counts_by_solver": by_s,
    }
    if layer_norm:
      stats_out["layer"] = layer_norm
    if solver_norm:
      stats_out["solver"] = solver_norm
    if args.json:
      print(json.dumps(stats_out, indent=2))
    else:
      print(f"Total Ansys API catalog entries: {stats_out['total_entries']}")
      print("By layer:")
      for k, c in sorted(stats_out["counts_by_layer"].items()):
        print(f"  {k}: {c}")
      print("By solver:")
      for k, c in sorted(stats_out["counts_by_solver"].items()):
        print(f"  {k}: {c}")
    return 0

  res = search_ansys_api(
      search_str,
      layer=args.layer,
      solver=args.solver,
      module=args.module,
      kind=args.kind,
      limit=args.limit,
      catalog_path=cat_path,
      refs_dir=refs_path,
  )
  if args.json:
    print(json.dumps(res, indent=2))
  else:
    print(format_markdown_table(res))
  return 0 if res.get("ok") else 1


if __name__ == "__main__":
  # Skip interpreter teardown (cyclic GC over ~300k cached catalog objects
  # costs ~50 ms) once output is flushed; library imports are unaffected.
  _rc = main()
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(_rc)
