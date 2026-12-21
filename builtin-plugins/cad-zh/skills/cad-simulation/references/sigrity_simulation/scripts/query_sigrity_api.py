#!/usr/bin/env python3
"""Standalone CLI and library for querying the Cadence Sigrity API catalog.

Supports literal-first, regex-fallback, and field-weighted BM25F search across
all 11 Cadence Sigrity / Clarity 3D / Celsius / PowerTree / PSpice / Allegro /
T2B layers (`sigrity_tcl`, `clarity_tcl`, `celsius_tcl`, `spd_format`,
`amm_python`, `clarity_python`, `sda_tcl`, `cli`, `commander_json`,
`pspice_netlist`, `t2b_format`), 16 solvers (`powerdc`, `powersi`,
`clarity3d_layout`, `clarity3d_workbench`, `clarity3d_transient`, `powertree`,
`optimize_pi`, `xtractim`, `xcitepi`, `broadband_spice`, `celsius`, `pspice`,
`extracta`, `t2b`, `spdgen`, `common`), and evidence-backed `verified` status
(`live-verified`, `doc-only`, `NOT verified`).

Loads the prebuilt `sigrity_api_catalog.json.gz` index when present, overlays
live rows from `../references/*.md` when modified, and falls back cleanly to
parsing `../references/*.md` when the `.gz` catalog is absent.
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
  import argparse  # pylint: disable=g-import-not-at-top
  from collections.abc import Iterable, Mapping, Sequence  # pylint: disable=g-import-not-at-top
  import pathlib  # pylint: disable=g-import-not-at-top
  from typing import Any  # pylint: disable=g-import-not-at-top


SCHEMA_VERSION = "1.3"
EXPECTED_COLUMNS = [
    "vendor",
    "module",
    "signature",
    "purpose",
    "layer",
    "solver",
    "verified",
]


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

VALID_LAYERS: tuple[str, ...] = _CORE.SIGRITY_LAYERS
VALID_SOLVERS: tuple[str, ...] = _CORE.SIGRITY_SOLVERS
VALID_VERIFIED_VALUES: tuple[str, ...] = _CORE.VALID_VERIFIED_VALUES
VERIFIED_ALIASES: dict[str, str] = dict(_CORE.VERIFIED_ALIASES)
LAYER_ALIASES: dict[str, str] = dict(_CORE.SIGRITY_LAYER_ALIASES)
LAYER_UMBRELLAS: dict[str, frozenset[str]] = dict(_CORE.SIGRITY_LAYER_UMBRELLAS)
SOLVER_ALIASES: dict[str, str] = dict(_CORE.SIGRITY_SOLVER_ALIASES)
_EXPANDED_SOLVERS: dict[str, frozenset[str]] = dict(
    _CORE.SIGRITY_EXPANDED_SOLVERS
)

_CJK_RE = re.compile(
    r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff01-\uffef]"
)
_DEID_RE = re.compile(
    r"(/usr/local/[g]oogle/home/\S*|My["
    r" ]Drive\b|C:\\Users\\[^\\\s]+|\bG[6]51-\d+)",
    re.IGNORECASE,
)
_API_HEADER_FIRST = re.compile(r"^(calling\s+)?language\b", re.IGNORECASE)
_API_HEADER_LAST = re.compile(r"^purpose\b", re.IGNORECASE)
_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")
_SINGLE_CODE_SPAN = re.compile(r"^`([^`]*)`$")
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
  """Normalizes a user `--layer` value to a canonical Sigrity layer token."""
  raw = (layer or "").strip().lower().replace("-", "_").replace(" ", "_")
  if not raw:
    return ""
  return LAYER_ALIASES.get(raw, raw)


def normalize_solver(solver: str) -> str:
  """Normalizes a user `--solver` value to a canonical Sigrity solver token."""
  raw = (solver or "").strip().lower().replace("-", "_").replace(" ", "_")
  if not raw:
    return ""
  return SOLVER_ALIASES.get(raw, raw)


def normalize_verified(verified: str) -> str:
  """Normalizes a user `--verified` value to a canonical Schema 1.3 token."""
  raw = (verified or "").strip()
  if not raw:
    return ""
  if raw in VALID_VERIFIED_VALUES:
    return raw
  key = re.sub(r"[\s_-]+", "_", raw.lower())
  return VERIFIED_ALIASES.get(key, VERIFIED_ALIASES.get(raw.lower(), raw))


_CANONICAL_STRIPLINE_SPD_MOD = (
    "Python (scripts/02_geometry/powersi_stripline_diff_spd.py)"
)
_CANONICAL_STRIPLINE_SPD_SIG = (
    "generate(spec_path, out_spd) + sigrity::add diffPair {<P>} {<N>} {!} +"
    " sigrity::update workflow -product {PowerSI} -workflowkey {TraceCheck} {!}"
)
_CANONICAL_STRIPLINE_SPD_PURP = (
    "Generates coupled stripline .spd geometry, runs PowerSI 2D TraceCheck"
    " (PowerSI.exe -noui -b -tcl), and extracts <SegL> / <SegC> from"
    " TraceCKResult.xml."
)


def _canonicalize_sigrity_ref_row(
    mod_clean: str, sig_clean: str, purp_clean: str
) -> tuple[str, str, str]:
  """Repairs legacy script rows in reference overlays to live-verified syntax."""
  if (
      mod_clean == _CANONICAL_STRIPLINE_SPD_MOD
      and "switch workflow" in sig_clean.lower()
  ):
    return (
        mod_clean,
        _CANONICAL_STRIPLINE_SPD_SIG,
        _CANONICAL_STRIPLINE_SPD_PURP,
    )
  return mod_clean, sig_clean, purp_clean


def infer_sigrity_verified(purpose: str = "", signature: str = "") -> str:
  """Infers default `verified` value for 4-col/6-col fallback or overlay rows."""
  pl = (purpose or "").strip()
  sl = (signature or "").strip().lower()
  # Detect legacy NOT verified Tcl prefixes for fallback catalog tagging.
  legacy_prefixes = ("sigrity::selectnet", "sigrity::switch workflow")
  if (
      pl.startswith("NOT verified")
      or "networkrlgc" in sl
      or sl.startswith(legacy_prefixes)
      or (
          "-simmode" in sl and ("impedancecheck" in sl or "couplingcheck" in sl)
      )
  ):
    return "NOT verified"
  return "doc-only"


def infer_sigrity_layer(
    module: str,
    signature: str = "",
    purpose: str = "",
    md_filename: str = "",
) -> str:
  """Infers canonical Sigrity API layer from module, signature, and purpose."""
  mc = module.strip()
  ml = mc.lower()
  sl = signature.strip().lower()
  pl = purpose.strip().lower()
  fl = os.path.basename(md_filename).lower()

  if (
      "commander_json" in ml
      or "commander json" in ml
      or "json (" in ml
      or ("celsiusec" in ml and "json" in ml)
  ):
    return "commander_json"

  if (
      "t2b_format" in ml
      or "t2b format" in ml
      or (".t2b" in ml and not sl.endswith(".exe"))
      or (signature.strip().startswith("[") and signature.strip().endswith("]"))
  ):
    return "t2b_format"

  if (
      "clarity_python" in ml
      or "cmsa3d" in ml
      or "cmsaoptimality" in ml
      or sl.startswith(("cmsa3d.", "cmsaoptimality."))
  ):
    return "clarity_python"

  if (
      "amm_python" in ml
      or "ammworkflow" in ml
      or sl.startswith(("ammworkflow", "powertree."))
      or (
          "python" in ml
          and any(
              k in (ml + " " + sl + " " + pl)
              for k in ("powertree", "ammworkflow", "anmodmgr", "amlibgen")
          )
      )
  ):
    return "amm_python"

  if (
      "sda_tcl" in ml
      or "sdareliability" in ml
      or sl.startswith("sdareliability::")
  ):
    return "sda_tcl"

  if (
      "pspice_netlist" in ml
      or "pspice netlist" in ml
      or sl.startswith((
          ".options",
          ".print",
          ".four",
          ".ac ",
          ".tran ",
          ".temp ",
          ".probe",
          ".subckt",
          ".ends",
          ".param",
          ".step",
          ".dc ",
      ))
  ):
    return "pspice_netlist"

  if (
      "batch cli" in ml
      or ml.startswith("cli")
      or "allegro cli" in ml
      or "cli / tcl" in ml
      or "ecad translator" in ml
      or "translator (" in ml
      or (bool(sl) and ".exe" in sl.split()[0])
      or sl.startswith((
          "powerdc.exe",
          "powersi.exe",
          "clarity3dlayout.exe",
          "clarity3dworkbench.exe",
          "fdtddesigner.exe",
          "optimizepi.exe",
          "xtractim.exe",
          "xcitepicon.exe",
          "broadbandspice.exe",
          "bbscon.exe",
          "amlibgen.exe",
          "celsius.exe",
          "celsius3d.exe",
          "celsiuscfd.exe",
          "commander.exe",
          "t2b.exe",
          "spdgen.exe",
          "cda.exe",
          "bnpviewer.exe",
          "psp_cmd.exe",
          "pspice.exe",
          "extracta",
          "brd2spd",
          "mcm2spd",
          "odb2spd",
          "gds2spd",
          "dxf2spd",
          "spdlinks",
          "techfile",
          "sigritysuite",
      ))
  ):
    return "cli"

  if (
      ".spd" in ml
      or "spdformat" in ml
      or "spd_format" in ml
      or (
          fl.startswith("sigrity_spd_format") and not sl.startswith("sigrity::")
      )
  ):
    return "spd_format"

  if (
      "celsiustcl" in ml
      or "celsius_tcl" in ml
      or "celsius 2d/3d" in ml
      or "celsius3d" in ml
      or "celsiuscfd" in ml
      or sl.startswith("celsius::")
  ):
    return "celsius_tcl"

  if (
      "clarity3dworkbenchtcl" in ml
      or "clarity3dtransientsolvertclcmd" in ml
      or "clarity_tcl" in ml
      or sl.startswith("clarity3d::")
  ):
    return "clarity_tcl"

  return "sigrity_tcl"


def infer_sigrity_solver(
    layer: str,
    module: str,
    signature: str = "",
    purpose: str = "",
) -> str:
  """Infers canonical Sigrity solver token from layer, module, signature, and purpose."""
  ml = module.strip().lower()
  sl = signature.strip().lower()
  pl = purpose.strip().lower()
  comb = f"{ml} {sl} {pl}"

  if layer == "commander_json":
    return "celsius"
  if layer == "t2b_format":
    return "t2b"
  if layer == "clarity_python":
    return "clarity3d_workbench"
  if layer == "celsius_tcl":
    return "celsius"
  if layer == "pspice_netlist":
    return "pspice"
  if layer == "clarity_tcl":
    if "clarity3dtransientsolvertclcmd" in ml or "fdtd" in ml:
      return "clarity3d_transient"
    if "clarity 3d layout" in ml or "clarity3d_um" in ml or "3dfemport" in sl:
      return "clarity3d_layout"
    return "clarity3d_workbench"

  if layer in ("amm_python", "sda_tcl"):
    if any(
        k in sl
        for k in (
            "generatedesignvariations",
            "launchbatchsimulations",
            "registerconstraintcustomcheck",
        )
    ):
      return "common"
    if (
        "powertree" in comb
        or "ptree" in comb
        or "ammworkflow" in sl
        or "amlibgen" in comb
        or "buildpowertopology" in sl
    ):
      return "powertree"
    return "common"

  if layer == "cli":
    if "t2b.exe" in sl:
      return "t2b"
    if "spdgen" in sl or "psspeedem" in sl:
      return "spdgen"
    if "fdtddesigner" in sl:
      return "clarity3d_transient"
    if "xcitepi" in sl:
      return "xcitepi"
    if "psp_cmd" in sl or "pspice" in sl:
      return "pspice"
    if any(
        k in sl
        for k in (
            "extracta",
            "techfile",
            "brd2spd",
            "mcm2spd",
            "odb2spd",
            "gds2spd",
            "dxf2spd",
            "spdlinks",
        )
    ):
      return "extracta"
    if "powerdc" in sl and "powersi" in sl:
      return "common"
    if "powertree" in sl or "amlibgen" in sl or "amm.exe" in sl:
      return "powertree"
    if "powerdc" in sl or "-pspowerdc" in sl:
      return "powerdc"
    if "powersi" in sl or "-pspowersi" in sl:
      return "powersi"
    if "clarity3dlayout" in sl or "clarity 3d layout" in ml:
      return "clarity3d_layout"
    if "clarity3dworkbench" in sl:
      return "clarity3d_workbench"
    if "optimizepi" in sl:
      return "optimize_pi"
    if "xtractim" in sl:
      return "xtractim"
    if "broadbandspice" in sl or "bbscon" in sl:
      return "broadband_spice"
    if "celsius" in sl or "commander.exe" in sl:
      return "celsius"
    return "common"

  if layer == "spd_format":
    if ".powerdc" in sl or "endpowerdc" in sl:
      return "powerdc"
    if ".powersi" in sl or "endpowersi" in sl:
      return "powersi"
    return "common"

  # sigrity_tcl
  if "t2b" in ml:
    return "t2b"
  if "spdgen" in ml or "speedem" in ml:
    return "spdgen"
  if "xcitepi" in ml or "xpidme" in sl or "xpi_" in sl:
    return "xcitepi"
  if "clarity3dtransientsolvertclcmd" in ml or "fdtddesigner" in ml:
    return "clarity3d_transient"
  if (
      "optimizepi" in ml
      or "`opi_ug`" in pl
      or "opioption" in sl
      or "opitargetimpedance" in sl
      or "impedancebitmap" in sl
      or "impedanceplot" in sl
      or "schemedata" in sl
  ):
    return "optimize_pi"

  if (
      "xtractim" in ml
      or "`xtractim_ug`" in pl
      or "ximoption" in sl
      or "outputacr" in sl
      or "perpinrlenableinductor" in sl
  ):
    return "xtractim"

  if "broadband" in ml or "`bbs_ug`" in pl or "bbsoption" in sl:
    return "broadband_spice"

  if (
      "powertree" in ml
      or "`power_tree_ug`" in pl
      or "ptassignmodel" in sl
      or "sigrity::pwt" in sl
      or "apply powertree" in sl
  ):
    return "powertree"

  if (
      "celsius" in ml
      or "`celsius2dug`" in pl
      or "thermalcondition" in sl
      or "ipc2581" in sl
  ):
    return "celsius"

  if (
      "clarity 3d layout" in ml
      or ("`clarity3d_um`" in pl and "layout/pdc/psi" not in ml)
      or any(
          k in sl
          for k in (
              "3dfemport",
              "3dfemextraction",
              "dynamicclarity3d",
              "wave3d",
              "femfrequency",
              "orderofbasisfunctions",
              "intelligentmtb",
              "spdif_option",
          )
      )
  ):
    return "clarity3d_layout"

  if (
      "sigrity:: powerdc" in ml
      or "`sigrity::` powerdc" in ml
      or (
          "powerdc" in ml and "powersi" not in ml and "layout/pdc/psi" not in ml
      )
      or ("`pdc_ug`" in pl and "layout/pdc/psi" not in ml)
      or any(
          k in sl
          for k in (
              "pdcresist",
              "pdcvrm",
              "pdcsink",
              "pdcsimmode",
              "pdcaccuracymode",
              "pdcconplanelayer",
              "pdcresults",
              "pdcpinviacurvol",
              "pdcelem",
              "pdcpowerlossresolution",
              "pdcautosaveexcelresult",
              "resistancemeasurement",
              "irdropanalysis",
              "electrothermal",
              "autoexportdist2txt",
              "globaltemperature",
              "savebgafilesbynet",
              "temperaturemapfile",
          )
      )
  ):
    return "powerdc"

  if (
      "sigrity:: powersi" in ml
      or "`sigrity::` powersi" in ml
      or (
          "powersi" in ml and "powerdc" not in ml and "layout/pdc/psi" not in ml
      )
      or ("`psi_ug`" in pl and "layout/pdc/psi" not in ml)
      or any(
          k in sl
          for k in (
              "tracecheck",
              "dcfitted_customized",
              "calcdcpoint",
              "enableoutputtouchstone1",
              "resultfilehastouchstone",
              "iscoupline",
              "isimpedance",
              "polygonsimplify",
              "cplinereport",
              "vrnresults",
              "vsdp",
              "sigrity::psi",
              "add freq",
              "update freq",
          )
      )
  ):
    return "powersi"

  return "common"


def infer_sigrity_layer_and_solver(
    module: str,
    signature: str = "",
    purpose: str = "",
    md_filename: str = "",
) -> tuple[str, str]:
  """Returns `(layer, solver)` for a Sigrity catalog entry."""
  layer = infer_sigrity_layer(module, signature, purpose, md_filename)
  solver = infer_sigrity_solver(layer, module, signature, purpose)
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
      purp_clean = (
          clean_str(purp_raw, 220)
          or "No description in the vendor documentation."
      )
      if not mod_clean or not sig_clean:
        continue
      mod_clean, sig_clean, purp_clean = _canonicalize_sigrity_ref_row(
          mod_clean, sig_clean, purp_clean
      )
      layer, solver = infer_sigrity_layer_and_solver(
          mod_clean, sig_clean, purp_clean, md_path
      )
      ver = infer_sigrity_verified(purp_clean, sig_clean)
      key = ("sigrity", mod_clean, sig_clean)
      if key in seen:
        continue
      seen.add(key)
      rows.append(
          ["sigrity", mod_clean, sig_clean, purp_clean, layer, solver, ver]
      )
  return rows


def _default_catalog_path_str() -> str:
  """Fast `os.path` resolution of `sigrity_api_catalog.json.gz`."""
  here = os.path.dirname(os.path.abspath(__file__))
  p_abs = os.path.join(here, "sigrity_api_catalog.json.gz")
  if os.path.isfile(p_abs):
    return p_abs
  p_real = os.path.join(os.path.realpath(here), "sigrity_api_catalog.json.gz")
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
  """Resolves `sigrity_api_catalog.json.gz` across script and test runfiles."""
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
      ver = (
          r[6] if (len(r) >= 7 and r[6]) else infer_sigrity_verified(r[3], r[2])
      )
      out.append([r[0], r[1], r[2], r[3], r[4], r[5], ver])
    elif len(r) >= 4:
      lyr, slv = infer_sigrity_layer_and_solver(r[1], r[2], r[3])
      ver = infer_sigrity_verified(r[3], r[2])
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
      ver = infer_sigrity_verified(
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
  if not isinstance(manifest, list) or not os.path.isdir(refs_root):
    return False
  try:
    current: list[list[Any]] = []
    with os.scandir(refs_root) as it:
      for entry in it:
        if entry.name.endswith(".md") and entry.is_file():
          current.append([entry.name, entry.stat().st_size])
    current.sort(key=lambda x: x[0])
    return current == manifest
  except OSError:
    return False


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
      (r[1], r[2]) for r in entries if len(r) >= 3
  }
  added_rows: list[list[str]] = []

  for md_path in sorted(glob.glob(os.path.join(ref_root, "*.md"))):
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
      purp_clean = (
          clean_str(purp_raw, 220)
          or "No description in the vendor documentation."
      )
      mod_clean, sig_clean, purp_clean = _canonicalize_sigrity_ref_row(
          mod_clean, sig_clean, purp_clean
      )
      if not sig_clean or sig_clean in existing_sigs:
        continue
      if not mod_clean or (mod_clean, sig_clean) in existing_keys:
        continue
      layer, solver = infer_sigrity_layer_and_solver(
          mod_clean, sig_clean, purp_clean, md_path
      )
      ver = infer_sigrity_verified(purp_clean, sig_clean)
      existing_sigs.add(sig_clean)
      existing_keys.add((mod_clean, sig_clean))
      added_rows.append(
          ["sigrity", mod_clean, sig_clean, purp_clean, layer, solver, ver]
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
) -> dict[str, Any]:
  """Loads and caches the Sigrity catalog with live `references/*.md` overlay."""
  global _CACHED_CATALOG
  if _CACHED_CATALOG is None:
    _CACHE.clear()
    _CORE._RUNTIME_INDEX_CACHE.clear()  # pylint: disable=protected-access

  cat_resolved = (
      os.fspath(catalog_path)
      if catalog_path is not None
      else _default_catalog_path_str()
  )
  refs_resolved = (
      os.fspath(refs_dir)
      if refs_dir is not None
      else _default_refs_dir_str(catalog_path)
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

    if os.path.isdir(refs_resolved) and not _refs_manifest_matches(
        loaded, refs_resolved
    ):
      _overlay_reference_rows(loaded, refs_resolved)

    _CACHE[cache_key] = loaded
    _CACHED_CATALOG = loaded
    return loaded

  # Fallback: pure Markdown parsing when sigrity_api_catalog.json.gz is absent.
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
  return infer_sigrity_layer(row[1], row[2], row[3] if len(row) > 3 else "")


def _row_solver(row: Sequence[str]) -> str:
  if len(row) >= 6 and row[5]:
    return row[5]
  lyr = _row_layer(row)
  return infer_sigrity_solver(
      lyr, row[1], row[2], row[3] if len(row) > 3 else ""
  )


def _row_verified(row: Sequence[str]) -> str:
  if len(row) >= 7 and row[6]:
    return row[6]
  return infer_sigrity_verified(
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
    return "sigrity::|clarity3d::|celsius::"
  return "|".join(dict.fromkeys(tokens[:4]))


def format_markdown_table(result: Mapping[str, Any]) -> str:
  """Formats `search_sigrity_api()` output as a 3-column Markdown table."""
  if not result.get("ok"):
    err = result.get("error", {})
    if isinstance(err, dict):
      return f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}"
    return f"ERROR: {err}"
  matches = result.get("matches", [])
  match_count = result.get("match_count", 0)
  lines = [
      (
          "# Cadence Sigrity API Search Results"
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
        "No matching Cadence Sigrity API entries found (0 matches). Try a"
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


def search_sigrity_api(
    query: str = "",
    *,
    layer: str = "",
    solver: str = "",
    verified: str = "",
    module: str = "",
    kind: str = "",
    limit: int = 15,
    include_members: bool = False,
    catalog: Mapping[str, Any] | None = None,
    catalog_path: str | pathlib.Path | None = None,
    refs_dir: str | pathlib.Path | None = None,
) -> dict[str, Any]:
  """Searches the Cadence Sigrity API catalog via unified `search_core.search`."""
  if isinstance(limit, bool) or int(limit) <= 0:
    return {
        "ok": False,
        "error": {
            "code": "INVALID_ARGUMENT",
            "message": f"--limit must be a positive integer (got {limit!r}).",
        },
        "matches": [],
    }
  pre = _CORE.resolve_filters(
      scope_vendor="sigrity",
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
      scope_vendor="sigrity",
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


search_catalog = search_sigrity_api
query_catalog = search_sigrity_api


def get_api_detail(
    ids: str | Sequence[str],
    *,
    refs_dir: str | pathlib.Path | None = None,
    max_members: int = 200,
    catalog_path: str | pathlib.Path | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated Sigrity catalog records via `search_core`."""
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
      vendor="sigrity",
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
  """Rewrites `--search -noui` to `--search=-noui` for argparse."""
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
  """Builds the CLI argument parser for `query_sigrity_api.py`."""
  import argparse  # pylint: disable=g-import-not-at-top

  parser = argparse.ArgumentParser(
      description=(
          "Query the Cadence Sigrity API catalog across 11 layers, 16"
          " solvers, and evidence-backed verified status."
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
      help="Optional override path to sigrity_api_catalog.json.gz.",
  )
  parser.add_argument(
      "--refs-dir",
      default=None,
      help="Optional override path to references/ directory.",
  )
  return parser


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entry point for `query_sigrity_api.py`."""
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
      data = load_catalog(args.catalog, refs_dir=args.refs_dir)
      entries = data.get("entries", [])
      by_v, by_l, by_s, by_ver = _recompute_counts(entries)
      counts_by_vendor = dict(data.get("counts_by_vendor", by_v))
      counts_by_layer = dict(data.get("counts_by_layer", by_l))
      counts_by_solver = dict(data.get("counts_by_solver", by_s))
      counts_by_verified = dict(data.get("counts_by_verified", by_ver))

      layer_norm = normalize_layer(args.layer)
      umbrella_layers = LAYER_UMBRELLAS.get(
          (args.layer or "").strip().lower(), frozenset()
      )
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
            if (
                not layer_norm
                or _row_layer(r) == layer_norm
                or _row_layer(r) in umbrella_layers
            )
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
            "Cadence Sigrity API Catalog (schema"
            f" {stats_payload['schema_version']}):"
            f" {stats_payload['total_entries']} entries"
        )
        print("  By layer   :", json.dumps(stats_payload["counts_by_layer"]))
        print("  By solver  :", json.dumps(stats_payload["counts_by_solver"]))
        print("  By verified:", json.dumps(stats_payload["counts_by_verified"]))
      return 0

    res = search_sigrity_api(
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
