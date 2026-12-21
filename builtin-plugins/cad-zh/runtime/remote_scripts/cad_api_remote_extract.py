"""Read-only remote Windows CAD/EDA API symbol extractor runner.

Executed on a paired Windows CAD host via GemCAD Uplink or SSH to run
`cad_api_extractors.extract_local_suite_index` locally against installed
Siemens NX, SolidWorks, PTC Creo, or Cadence Allegro stubs, typelibs, and
vendor samples without launching any interactive CAD session.

Prints a single marker-prefixed JSON line carrying a zlib+base64 payload so
the Linux/macOS MCP server can populate its local SQLite FTS5 `cad_api_lookup`
cache once per Windows installation.

Pure standard library, Python >= 3.10, zero external or corporate dependencies.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping
import json
import os
import socket
import sys
import types
from typing import Any
import zlib

RESULT_MARKER = "__GEMCAD_CAD_API_EXTRACT__:"
_MAX_EXTRACTORS_SOURCE_BYTES = 2 * 1024 * 1024
_REMOTE_MODULE_NAME = "_gemcad_remote_cad_api_extractors"


def _stat_binary_paths(paths: Any) -> list[list[Any]]:
  """Stats Windows installation binaries locally for cache fingerprinting."""
  entries: list[list[Any]] = []
  for raw_path in sorted(str(p) for p in paths or () if str(p or "").strip()):
    abs_path = os.path.abspath(raw_path)
    try:
      st = os.stat(abs_path)
      entries.append([abs_path, int(st.st_size), int(st.st_mtime_ns)])
    except OSError:
      entries.append([abs_path, -1, -1])
  return entries


def _emit(payload: Mapping[str, Any]) -> None:
  print(
      RESULT_MARKER
      + json.dumps(payload, separators=(",", ":"), ensure_ascii=True)
  )


def _load_extractors_module(extractors_zlib_b64: str) -> types.ModuleType:
  """Decompresses and loads `cad_api_extractors` in an isolated module."""
  raw_compressed = base64.b64decode(extractors_zlib_b64.encode("ascii"))
  decomp = zlib.decompressobj()
  source_bytes = decomp.decompress(
      raw_compressed, _MAX_EXTRACTORS_SOURCE_BYTES + 1
  )
  if (
      len(source_bytes) > _MAX_EXTRACTORS_SOURCE_BYTES
      or decomp.unconsumed_tail
      or not decomp.eof
  ):
    raise ValueError(
        "Extractor source payload exceeds size limit or is truncated."
    )
  source_text = source_bytes.decode("utf-8")
  mod = types.ModuleType(_REMOTE_MODULE_NAME)
  sys.modules[_REMOTE_MODULE_NAME] = mod
  try:
    exec(compile(source_text, "<cad_api_extractors>", "exec"), mod.__dict__)  # pylint: disable=exec-used
  except Exception:
    sys.modules.pop(_REMOTE_MODULE_NAME, None)
    raise
  return mod


def main(cfg: Mapping[str, Any]) -> None:
  """Extracts CAD/EDA API symbols on Windows and prints a compressed JSON line.

  Args:
    cfg: Configuration dict with `suite`, optional `version`, and
      `extractors_zlib_b64` (zlib+base64 encoded `cad_api_extractors.py`).
  """
  suite = str(cfg.get("suite") or "").strip().lower()
  version = str(cfg.get("version") or "").strip()
  extractors_b64 = str(cfg.get("extractors_zlib_b64") or "").strip()
  if not suite or not extractors_b64:
    _emit({"ok": False, "error": "missing_suite_or_extractors"})
    return

  prev_mod = sys.modules.get(_REMOTE_MODULE_NAME)
  try:
    extractors_mod = _load_extractors_module(extractors_b64)
    extracted = extractors_mod.extract_local_suite_index(suite, version=version)
    raw_records = getattr(extracted, "records", ()) or ()
    compact_records: list[list[Any]] = [
        [
            str(r.symbol),
            str(r.parent),
            str(r.kind),
            str(r.signature),
            str(r.doc_snippet),
            str(r.source_path),
            1 if r.is_sample else 0,
        ]
        for r in raw_records
    ]
    pkg_versions = getattr(extracted, "package_versions", None)
    clean_pkg_versions = (
        {str(k): str(v) for k, v in pkg_versions.items()}
        if isinstance(pkg_versions, Mapping)
        else {}
    )
    eff_suite = str(getattr(extracted, "suite", suite) or suite)
    eff_version = str(getattr(extracted, "version", version) or version)
    if not compact_records:
      _emit({
          "ok": False,
          "error": "no_symbols_found",
          "suite": eff_suite,
          "version": eff_version,
          "record_count": 0,
      })
      return
    bundle = {
        "suite": eff_suite,
        "version": eff_version,
        "remote_host": socket.gethostname() or "",
        "binary_entries": _stat_binary_paths(
            getattr(extracted, "binary_paths", ())
        ),
        "package_versions": clean_pkg_versions,
        "records": compact_records,
    }
    raw_json = json.dumps(
        bundle, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    compressed_b64 = base64.b64encode(zlib.compress(raw_json, level=9)).decode(
        "ascii"
    )
    _emit({
        "ok": True,
        "suite": bundle["suite"],
        "version": bundle["version"],
        "record_count": len(compact_records),
        "payload_zlib_b64": compressed_b64,
    })
  except Exception as exc:  # pylint: disable=broad-exception-caught
    _emit({"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]})
  finally:
    if prev_mod is None:
      sys.modules.pop(_REMOTE_MODULE_NAME, None)
    else:
      sys.modules[_REMOTE_MODULE_NAME] = prev_mod
