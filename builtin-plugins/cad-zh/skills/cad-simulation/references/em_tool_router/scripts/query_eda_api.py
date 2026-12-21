#!/usr/bin/env python3
"""Zero-dependency CLI and library to query the multi-vendor EDA API catalog.

Thin backward-compatible wrapper over sibling `search_core.py` supporting both
Schema 1.3 and Schema 1.4 catalogs across Ansys AEDT/PyEDB (`ansys`, `aedt`,
`pyedb`), Cadence Allegro and Sigrity, Keysight ADS, CST Studio Suite, and
Synopsys HSPICE/FineSim/WaveView.
"""

from __future__ import annotations

import json
import os
import sys
import types

TYPE_CHECKING = False
if TYPE_CHECKING:
  from collections.abc import Mapping, Sequence
  import pathlib
  from typing import Any



def _load_search_core() -> Any:
  """Loads sibling `search_core.py` across standalone, dynamic, and package runs."""
  here = os.path.dirname(os.path.abspath(__file__))
  for base in (here, os.path.dirname(os.path.realpath(__file__))):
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

# Re-export canonical filter and alias tables for callers (e.g. MCPs/toolkits).
VALID_VENDORS: tuple[str, ...] = _CORE.VALID_VENDORS
ANSYS_VENDORS: frozenset[str] = _CORE.ANSYS_VENDORS
ANSYS_LAYERS: tuple[str, ...] = _CORE.ANSYS_LAYERS
SIGRITY_LAYERS: tuple[str, ...] = _CORE.SIGRITY_LAYERS
ADS_LAYERS: tuple[str, ...] = _CORE.ADS_LAYERS
ADS_PYTHON_LAYERS: frozenset[str] = _CORE.ADS_PYTHON_LAYERS
CST_LAYERS: tuple[str, ...] = _CORE.CST_LAYERS
CST_PYTHON_LAYERS: frozenset[str] = _CORE.CST_PYTHON_LAYERS
CST_VBA_LAYERS: frozenset[str] = _CORE.CST_VBA_LAYERS
VALID_LAYERS: tuple[str, ...] = _CORE.VALID_LAYERS
ANSYS_SOLVERS: tuple[str, ...] = _CORE.ANSYS_SOLVERS
SIGRITY_SOLVERS: tuple[str, ...] = _CORE.SIGRITY_SOLVERS
ADS_SOLVERS: tuple[str, ...] = _CORE.ADS_SOLVERS
CST_SOLVERS: tuple[str, ...] = _CORE.CST_SOLVERS
VALID_SOLVERS: tuple[str, ...] = _CORE.VALID_SOLVERS
VALID_VERIFIED_VALUES: tuple[str, ...] = _CORE.VALID_VERIFIED_VALUES
VERIFIED_ALIASES: dict[str, str] = dict(_CORE.VERIFIED_ALIASES)
ANSYS_LAYER_ALIASES: dict[str, str] = dict(_CORE.ANSYS_LAYER_ALIASES)
ANSYS_LAYER_UMBRELLAS: dict[str, frozenset[str]] = dict(
    _CORE.ANSYS_LAYER_UMBRELLAS
)
ANSYS_SOLVER_ALIASES: dict[str, str] = dict(_CORE.ANSYS_SOLVER_ALIASES)
SIGRITY_LAYER_ALIASES: dict[str, str] = dict(_CORE.SIGRITY_LAYER_ALIASES)
SIGRITY_SOLVER_ALIASES: dict[str, str] = dict(_CORE.SIGRITY_SOLVER_ALIASES)
ADS_LAYER_ALIASES: dict[str, str] = dict(_CORE.ADS_LAYER_ALIASES)
ADS_SOLVER_ALIASES: dict[str, str] = dict(_CORE.ADS_SOLVER_ALIASES)
CST_LAYER_ALIASES: dict[str, str] = dict(_CORE.CST_LAYER_ALIASES)
CST_SOLVER_ALIASES: dict[str, str] = dict(_CORE.CST_SOLVER_ALIASES)
CORE_EM_SOLVERS: frozenset[str] = _CORE.CORE_EM_SOLVERS
NON_CORE_SOLVER_TOKENS: frozenset[str] = _CORE.NON_CORE_SOLVER_TOKENS

_CACHE: dict[str, dict[str, Any]] = {}
_CACHED_CATALOG: Any = True

_NO_CATALOG_NOTE = (
    "Offline vendor API catalog is not bundled in this distribution. Resolve"
    " signatures dynamically via `scripts/discover_vendor_docs.py`, live"
    " runtime introspection (`help()` / `dir()` / `-h`), locally installed"
    " vendor docs, or official online portals."
)

_KNOWN_CLI_FLAGS: frozenset[str] = frozenset({
    "--search",
    "-s",
    "--vendor",
    "-v",
    "--layer",
    "-l",
    "--solver",
    "--verified",
    "--module",
    "-m",
    "--kind",
    "--limit",
    "-n",
    "--detail",
    "--max-members",
    "--stats",
    "--json",
    "--catalog",
    "--help",
    "-h",
})
_VALUE_TAKING_FLAGS: frozenset[str] = frozenset({
    "--search",
    "-s",
    "--vendor",
    "-v",
    "--layer",
    "-l",
    "--solver",
    "--verified",
    "--module",
    "-m",
    "--kind",
    "--limit",
    "-n",
    "--detail",
    "--max-members",
    "--catalog",
})


def _default_catalog_path_str() -> str:
  """Resolves `eda_api_catalog.json.gz` relative to this script."""
  here = os.path.dirname(os.path.abspath(__file__))
  p_abs = os.path.join(here, "eda_api_catalog.json.gz")
  if os.path.isfile(p_abs):
    return p_abs
  p_real = os.path.join(os.path.realpath(here), "eda_api_catalog.json.gz")
  if os.path.isfile(p_real):
    return p_real
  return p_abs


def default_catalog_path() -> pathlib.Path:
  """Resolves `eda_api_catalog.json.gz` relative to this script."""
  import pathlib  # pylint: disable=g-import-not-at-top

  return pathlib.Path(_default_catalog_path_str())


def load_catalog(
    catalog_path: str | pathlib.Path | None = None,
    *,
    _skip_index: bool = False,
) -> dict[str, Any]:
  """Loads and caches the compressed (or plain JSON) EDA API catalog."""
  global _CACHED_CATALOG
  if _CACHED_CATALOG is None:
    _CACHE.clear()
    _CORE.clear_runtime_index_cache()
  key = (
      os.fspath(catalog_path)
      if catalog_path is not None
      else _default_catalog_path_str()
  )
  if key in _CACHE:
    _CACHED_CATALOG = _CACHE[key]
    return _CACHE[key]
  if _skip_index:
    import gc  # pylint: disable=g-import-not-at-top
    import zlib  # pylint: disable=g-import-not-at-top

    with open(key, "rb") as fp:
      raw = fp.read()
    if raw[:2] == b"\x1f\x8b":
      raw = zlib.decompress(raw, zlib.MAX_WBITS | 32)
    idx_pos = raw.find(b',"index":{')
    if idx_pos > 0:
      raw = raw[:idx_pos] + b"}"
    was_en = gc.isenabled()
    gc.disable()
    try:
      loaded: dict[str, Any] = json.loads(raw)
    finally:
      if was_en:
        gc.enable()
    return loaded
  loaded = _CORE.load_gzip_json(key)
  _CACHE[key] = loaded
  _CACHED_CATALOG = loaded
  return loaded


def search_catalog(
    query: str = "",
    *,
    vendor: str = "",
    module: str = "",
    layer: str = "",
    solver: str = "",
    verified: str = "",
    kind: str = "",
    limit: int = 25,
    include_members: bool = False,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    catalog: dict[str, Any] | None = None,
) -> dict[str, Any]:
  """Searches the unified EDA API catalog via `search_core.search`."""
  if (
      isinstance(limit, bool)
      or not isinstance(limit, int)
      or not 1 <= limit <= 500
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
    data: Mapping[str, Any] = catalog
  elif isinstance(catalog_path, dict):
    data = catalog_path
  else:
    explicit_catalog = catalog_path is not None
    try:
      data = load_catalog(catalog_path)
    except OSError:
      if explicit_catalog:
        return {
            "ok": False,
            "error": {
                "code": "NOT_FOUND",
                "message": "eda_api_catalog.json.gz was not found.",
            },
            "matches": [],
        }
      return {
          "ok": True,
          "catalog_bundled": False,
          "query": query.strip(),
          "vendor": vendor.strip().lower(),
          "layer": layer.strip().lower(),
          "solver": solver.strip().lower(),
          "verified": verified.strip(),
          "module": module.strip(),
          "total_catalog_entries": 0,
          "counts_by_vendor": {},
          "match_count": 0,
          "returned_count": 0,
          "matches": [],
          "note": _NO_CATALOG_NOTE,
      }
  return _CORE.search(
      query,
      data,
      vendor=vendor,
      module=module,
      layer=layer,
      solver=solver,
      verified=verified,
      kind=kind,
      limit=limit,
      max_limit=500,
      include_members=include_members,
      include_markdown=False,
      include_verified_field=True,
  )


def get_api_detail(
    ids: str | Sequence[str],
    *,
    vendor: str = "",
    refs_dir: str | pathlib.Path | None = None,
    max_members: int = 200,
    catalog_path: str | pathlib.Path | dict[str, Any] | None = None,
    catalog: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Hydrates full untruncated API records and members via `search_core`."""
  if catalog is not None:
    data: Mapping[str, Any] = catalog
  elif isinstance(catalog_path, dict):
    data = catalog_path
  else:
    explicit_catalog = catalog_path is not None
    try:
      data = load_catalog(catalog_path)
    except OSError:
      if explicit_catalog:
        return {
            "ok": False,
            "error": {
                "code": "NOT_FOUND",
                "message": "eda_api_catalog.json.gz was not found.",
            },
            "items": [],
            "count": 0,
            "not_found_ids": [],
        }
      normalized_ids, id_err = _CORE.coerce_detail_ids(ids)
      if normalized_ids is None:
        return _CORE.detail_err_payload("INVALID_ARGUMENT", id_err)
      if (
          isinstance(max_members, bool)
          or not isinstance(max_members, int)
          or not 1 <= max_members <= _CORE.DETAIL_MAX_MEMBERS
      ):
        return _CORE.detail_err_payload(
            "INVALID_ARGUMENT",
            "max_members must be an integer between 1 and"
            f" {_CORE.DETAIL_MAX_MEMBERS} (got {max_members!r}).",
        )
      return {
          "ok": True,
          "catalog_bundled": False,
          "items": [],
          "count": 0,
          "not_found_ids": normalized_ids,
          "max_members": max_members,
          "note": _NO_CATALOG_NOTE,
      }
  return _CORE.get_api_detail(
      ids,
      catalog=data,
      vendor=vendor,
      refs_dir=refs_dir,
      max_members=max_members,
  )


def match_reference_files(
    refs_dir: str | pathlib.Path | None,
    signature: str,
) -> list[str]:
  """Returns sorted `references/*.md` basenames mentioning `signature`."""
  return list(_CORE.match_reference_files(refs_dir, signature))


def format_markdown_table(result: dict[str, Any]) -> str:
  """Renders a search result dictionary as a 3-column Markdown table."""
  if not result.get("ok"):
    err = result.get("error") or {}
    return f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}"
  if result.get("note") and not result.get("matches"):
    return str(result["note"])
  matches = result.get("matches") or []
  match_count = int(result.get("match_count", len(matches)))
  lines = [
      (
          f"# EDA API Search Results ({result.get('returned_count', 0)} of"
          f" {match_count} matches; catalog size:"
          f" {result.get('total_catalog_entries', 0)})"
      ),
      "",
  ]
  if not matches:
    suggested = result.get("suggested_regex") or _CORE.suggest_regex(
        str(result.get("query", ""))
    )
    lines.append(
        "No matching EDA API entries found (0 matches). Try a broader regex"
        f' such as: `--search "{suggested}"`'
    )
    return "\n".join(lines)
  lines.extend([
      "| Calling Language / Module | Method Signature | Purpose |",
      "| :--- | :--- | :--- |",
  ])
  for m in matches:
    if m.get("layer"):
      tag = f"[{m['vendor']}/{m['layer']}/{m.get('solver', '')}]"
    else:
      tag = f"[{m['vendor']}]"
    lines.append(
        f"| `{tag} {m['module']}` | `{m['signature']}` | {m['purpose']} |"
    )
  return "\n".join(lines)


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


def _parse_args(argv: Sequence[str]) -> Any:
  import argparse  # pylint: disable=g-import-not-at-top

  parser = argparse.ArgumentParser(
      description=(
          "Search the multi-vendor EDA API catalog (ads, sigrity, ansys, aedt,"
          " pyedb, cst, allegro, snps)."
      )
  )
  parser.add_argument(
      "--search",
      "-s",
      default="",
      help="Case-insensitive regex, exact identifier, or keywords to search.",
  )
  parser.add_argument(
      "--vendor",
      "-v",
      default="",
      help=(
          "Filter by vendor: ads, sigrity, ansys (aedt+pyedb), aedt, pyedb,"
          " cst, allegro, snps."
      ),
  )
  parser.add_argument("--layer", "-l", default="", help="Filter by API layer.")
  parser.add_argument("--solver", default="", help="Filter by solver.")
  parser.add_argument(
      "--verified",
      default="",
      help=(
          "Filter Sigrity, ADS, or CST rows by verification status:"
          " live-verified, doc-only, NOT verified."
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
      help="Optional entry kind filter: api, doc, or all.",
  )
  parser.add_argument(
      "--limit",
      "-n",
      type=int,
      default=25,
      help="Maximum rows to return (1..500, default: 25).",
  )
  parser.add_argument(
      "--detail",
      default="",
      help=(
          "Comma-separated row_id, card_id, or family_id values to hydrate with"
          " full untruncated records and sibling members."
      ),
  )
  parser.add_argument(
      "--max-members",
      type=int,
      default=200,
      help="Maximum family_members per --detail item (1..500, default: 200).",
  )
  parser.add_argument(
      "--stats",
      action="store_true",
      help="Print total catalog entry counts by vendor.",
  )
  parser.add_argument(
      "--json",
      action="store_true",
      help="Emit structured JSON output instead of a Markdown table.",
  )
  parser.add_argument(
      "--catalog",
      default="",
      help="Optional path override to eda_api_catalog.json.gz.",
  )
  return parser.parse_args(_normalize_argv(argv))


def _emit(payload: dict[str, Any], as_json: bool) -> None:
  if as_json:
    print(json.dumps(payload, indent=2))
  else:
    print(format_markdown_table(payload))


def main(argv: Sequence[str] | None = None) -> int:
  """CLI entry point for `query_eda_api.py`."""
  args = _parse_args(list(sys.argv[1:] if argv is None else argv))
  cat_path = args.catalog if args.catalog else None

  if (
      args.stats
      and not args.search
      and not args.module
      and not args.layer
      and not args.solver
      and not args.verified
  ):
    try:
      data = load_catalog(cat_path, _skip_index=True)
    except OSError:
      if cat_path is not None:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "NOT_FOUND",
                    "message": "eda_api_catalog.json.gz was not found.",
                },
            },
            args.json,
        )
        return 1
      degraded_stats = {
          "ok": True,
          "catalog_bundled": False,
          "schema_version": None,
          "total_entries": 0,
          "counts_by_vendor": {},
          "note": _NO_CATALOG_NOTE,
      }
      if args.json:
        print(json.dumps(degraded_stats, indent=2))
      else:
        print(degraded_stats["note"])
      return 0

    full_counts: dict[str, int] = dict(data.get("counts_by_vendor", {}))
    if not full_counts and data.get("entries"):
      for row in data["entries"]:
        if row:
          full_counts[row[0]] = full_counts.get(row[0], 0) + 1
    valid_vendors = set(full_counts)
    if valid_vendors & ANSYS_VENDORS:
      valid_vendors.add("ansys")

    vendor_norm = args.vendor.strip().lower()
    if vendor_norm:
      if valid_vendors and vendor_norm not in valid_vendors:
        _emit(
            {
                "ok": False,
                "error": {
                    "code": "INVALID_ARGUMENT",
                    "message": (
                        f"Unknown vendor {args.vendor!r}; choose from:"
                        f" {', '.join(sorted(valid_vendors))}."
                    ),
                },
            },
            args.json,
        )
        return 1
      if vendor_norm == "ansys":
        counts_out = {
            v: full_counts[v] for v in ("aedt", "pyedb") if v in full_counts
        }
        total_out = sum(counts_out.values())
      else:
        counts_out = {vendor_norm: full_counts.get(vendor_norm, 0)}
        total_out = counts_out[vendor_norm]
    else:
      counts_out = full_counts
      total_out = data.get("total_entries", sum(full_counts.values()))

    stats: dict[str, Any] = {
        "ok": True,
        "schema_version": data.get("schema_version", "1.3"),
        "total_entries": total_out,
        "counts_by_vendor": counts_out,
    }
    if vendor_norm in ("sigrity", "ads", "cst"):
      pref = f"{vendor_norm}_"
      v_layers = dict(data.get(f"{pref}counts_by_layer", {}))
      v_solvers = dict(data.get(f"{pref}counts_by_solver", {}))
      v_ver = dict(data.get(f"{pref}counts_by_verified", {}))
      if (not v_layers or not v_solvers or not v_ver) and set(full_counts) == {
          vendor_norm
      }:
        v_layers = dict(data.get("counts_by_layer", {}))
        v_solvers = dict(data.get("counts_by_solver", {}))
        v_ver = dict(data.get("counts_by_verified", {}))
      if not v_layers or not v_solvers or not v_ver:
        v_layers, v_solvers, v_ver = {}, {}, {}
        for row in data.get("entries", ()):
          if row and row[0] == vendor_norm:
            _, _, _, _, lyr, slv, ver = _CORE.default_row_7(row)
            if lyr:
              v_layers[lyr] = v_layers.get(lyr, 0) + 1
            if slv:
              v_solvers[slv] = v_solvers.get(slv, 0) + 1
            if ver:
              v_ver[ver] = v_ver.get(ver, 0) + 1
      stats["counts_by_layer"] = v_layers
      stats["counts_by_solver"] = v_solvers
      stats["counts_by_verified"] = v_ver
    else:
      for k in ("counts_by_layer", "counts_by_solver"):
        if k in data and vendor_norm in ("", "ansys", "aedt", "pyedb"):
          stats[k] = data[k]
    if vendor_norm:
      stats["vendor"] = vendor_norm
    if args.json:
      print(json.dumps(stats, indent=2))
    else:
      print(f"Total EDA API catalog entries: {stats['total_entries']}")
      for v, c in sorted(stats["counts_by_vendor"].items()):
        print(f"  {v}: {c}")
    return 0

  if args.detail:
    detail_ids = [part.strip() for part in args.detail.split(",")]
    det = get_api_detail(
        detail_ids,
        vendor=args.vendor,
        max_members=args.max_members,
        catalog_path=cat_path,
    )
    if args.json:
      print(json.dumps(det, indent=2))
    elif not det.get("ok"):
      err = det.get("error") or {}
      print(f"ERROR [{err.get('code', 'ERROR')}]: {err.get('message', '')}")
    elif det.get("note") and not det.get("items"):
      print(det["note"])
    else:
      for item in det.get("items", ()):
        print(f"## {item['id']} ({item['vendor']}/{item['layer']})")
        print(f"- Module: `{item['module']}`")
        print(f"- Signature: `{item['signature']}`")
        print(f"- Purpose: {item['purpose']}")
        if item.get("alt_modules"):
          print(f"- Alt modules: {', '.join(item['alt_modules'])}")
        if item.get("family_total_count"):
          print(
              f"- Family `{item['family_id']}`"
              f" ({len(item['family_members'])} of"
              f" {item['family_total_count']}):"
          )
          for mem in item["family_members"]:
            print(f"  - `{mem['signature']}` — {mem['purpose']}")
      if det.get("not_found_ids"):
        print(f"Not found: {', '.join(det['not_found_ids'])}")
    return 0 if det.get("ok") else 1

  res = search_catalog(
      args.search,
      vendor=args.vendor,
      layer=args.layer,
      solver=args.solver,
      verified=args.verified,
      module=args.module,
      kind=args.kind,
      limit=args.limit,
      catalog_path=cat_path,
  )
  _emit(res, args.json)
  return 0 if res.get("ok") else 1


if __name__ == "__main__":
  _rc = main()
  sys.stdout.flush()
  sys.stderr.flush()
  os._exit(_rc)
