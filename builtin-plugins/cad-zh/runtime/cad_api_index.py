"""Local version-keyed CAD API index and crowdsourced verified hints lookup.

Provides a lazy-loaded MCP tool (`cad_api_lookup`) and a fast local-cache-only
error hint helper (`maybe_attach_error_hints`) that merge:
  1. A local SQLite FTS5 symbol/sample index cached per `(suite, version, host)`
     under a user-writable cache directory with atomic `os.replace` writes and
     binary mtime/size fingerprint invalidation.
  2. A curated, privacy-scrubbed, version-tagged verified hints pack
     (`data/cad_api_hints_pack.json`) cross-checked against the local index so
     removed or renamed APIs are never suggested.

This module uses pure Python stdlib plus optional GemCAD core helpers and
contains zero corporate-internal references so it works offline and in external
standalone distributions.
"""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
import contextlib
import dataclasses
import hashlib
import json
import os
import pathlib
import re
import socket
import sqlite3
import stat
import tempfile
import threading
import time
import types
from typing import Any
from urllib import parse as urllib_parse
import uuid
import zlib

import cad_api_extractors
import corp_overlay
import gemcad_uplink
import registry
import script_loader
import windows_bootstrap

_REMOTE_WINDOWS_SUITES: frozenset[str] = frozenset({
    "creo",
    "solidworks",
    "nx",
    "allegro",
})
_SUPPORTED_REMOTE_TRANSPORTS: frozenset[str] = frozenset({
    "local_windows",
    "uplink_v2",
    "ssh_control_master",
})
_REMOTE_EXTRACT_MARKER = "__GEMCAD_CAD_API_EXTRACT__:"
_REMOTE_EXTRACT_TIMEOUT_S = 45.0
_REMOTE_EXTRACT_FAIL_COOLDOWN_S = 120.0
_MAX_REMOTE_PAYLOAD_DECOMPRESSED_BYTES = 32 * 1024 * 1024

_REMOTE_COOLDOWN_LOCK = threading.Lock()
_REMOTE_EXTRACT_COOLDOWNS: dict[tuple[str, str], float] = {}

SUPPORTED_SUITES: tuple[str, ...] = (
    "creo",
    "solidworks",
    "nx",
    "allegro",
    "build123d",
    "cadquery",
)
_SUPPORTED_SUITE_SET: frozenset[str] = frozenset(SUPPORTED_SUITES)

_SUITE_ALIASES: Mapping[str, str] = types.MappingProxyType({
    "sw": "solidworks",
    "swx": "solidworks",
    "solidworks": "solidworks",
    "creo": "creo",
    "pfcls": "creo",
    "proe": "creo",
    "nx": "nx",
    "nxopen": "nx",
    "ug": "nx",
    "allegro": "allegro",
    "skill": "allegro",
    "pcb": "allegro",
    "orcad": "allegro",
    "build123d": "build123d",
    "b123d": "build123d",
    "cadquery": "cadquery",
    "cq": "cadquery",
    "opensource": "build123d",
    "ocp": "build123d",
})

_AUTODESK_UNSUPPORTED_GUIDANCE = (
    "Use `autodesk_execute_fusion_mcp(action='query_help_mcp', ...)` or"
    " consult the `gemcad-autodesk` skill reference."
)
_OPENSOURCE_UNSUPPORTED_GUIDANCE = (
    "Consult the `gemcad-opensource` skill reference (or"
    " `gemcad-spice-power` for ngspice)."
)
_CAE_UNSUPPORTED_GUIDANCE = "Consult the `gemcad-cae-bim-id` skill reference."
_PLM_UNSUPPORTED_GUIDANCE = "Consult the `gemcad-plm` skill reference."

_UNSUPPORTED_SUITE_GUIDANCE: Mapping[str, str] = types.MappingProxyType({
    "autodesk": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "fusion": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "fusion360": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "fusion_360": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "inventor": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "autocad": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "revit": _AUTODESK_UNSUPPORTED_GUIDANCE,
    "onshape": (
        "Consult the `gemcad-onshape` skill reference or use"
        " `onshape_eval_or_edit_featurescript`."
    ),
    "featurescript": (
        "Consult the `gemcad-onshape` skill reference or use"
        " `onshape_eval_or_edit_featurescript`."
    ),
    "catia": "Consult the `gemcad-catia` skill reference.",
    "3dexperience": "Consult the `gemcad-catia` skill reference.",
    "altium": "Consult the `gemcad-altium` skill reference.",
    "ltspice": "Consult the `gemcad-altium` skill reference.",
    "freecad": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "openscad": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "kicad": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "ngspice": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "calculix": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "gmsh": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "blender": (
        "Consult the `gemcad-blender` skill reference, run"
        " `blender_mcp_execute(action='list_tools')` when connected to the"
        " Blender Lab MCP server, or inspect live `bpy` signatures via"
        " `blender_studio_render(render=False, python_code=...)`."
    ),
    "mujoco": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "ezdxf": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "trimesh": _OPENSOURCE_UNSUPPORTED_GUIDANCE,
    "solidcraft": (
        "Use `solidcraft_execute(action='find_commands', query=...)` or"
        " `solidcraft_execute(action='list_tools')`."
    ),
    "ansys": _CAE_UNSUPPORTED_GUIDANCE,
    "pyaedt": _CAE_UNSUPPORTED_GUIDANCE,
    "hfss": _CAE_UNSUPPORTED_GUIDANCE,
    "fluent": _CAE_UNSUPPORTED_GUIDANCE,
    "abaqus": _CAE_UNSUPPORTED_GUIDANCE,
    "comsol": _CAE_UNSUPPORTED_GUIDANCE,
    "rhino": _CAE_UNSUPPORTED_GUIDANCE,
    "keyshot": _CAE_UNSUPPORTED_GUIDANCE,
    "windchill": _PLM_UNSUPPORTED_GUIDANCE,
    "teamcenter": _PLM_UNSUPPORTED_GUIDANCE,
    "plm": _PLM_UNSUPPORTED_GUIDANCE,
    "arena": _PLM_UNSUPPORTED_GUIDANCE,
    "agile": _PLM_UNSUPPORTED_GUIDANCE,
})

SCHEMA_VERSION = "2"
MAX_RESPONSE_BYTES = 1500
MAX_MATCHES = 5
MAX_LIMIT = 10
MAX_VERIFIED_HINTS = 2
MAX_ERROR_HINTS_BYTES = 600
MAX_SIGNATURE_CHARS = 160
MAX_PATTERN_CHARS = 200
MAX_GOTCHA_CHARS = 140
MAX_QUERY_CHARS = 256

_REQUIRED_HINT_FIELDS: tuple[str, ...] = (
    "hint_id",
    "suite",
    "version",
    "symbol_or_error_fingerprint",
    "working_pattern",
    "gotcha",
    "verified_source",
)

_GENERIC_CAD_FILENAMES: frozenset[str] = frozenset({
    "part.prt",
    "model.prt",
    "assembly.asm",
    "part.sldprt",
    "assembly.sldasm",
    "board.brd",
    "out.step",
    "model.step",
    "part.step",
    "part.stp",
})

# Precompiled privacy-scrubbing regexes (zero corporate-specific substrings).
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_IPV4_RE = re.compile(
    r"\b(?:(?:25[0-5]|2[0-4]\d|[01]?\d\d?)\.){3}"
    r"(?:25[0-5]|2[0-4]\d|[01]?\d\d?)(?::\d{1,5})?\b"
)
_WINDOWS_PATH_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])[A-Za-z]:[/\\]|\\\\)[^\s,;'\")<>]+"
)
_URL_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]{1,15}://"
    r"(?:<[A-Za-z0-9_.-]+>|[^\s,;'\")<>])+"
    r"(?:;+(?:<[A-Za-z0-9_.-]+>|[^\s,;'\")<>])+)*"
)
_URL_PLACEHOLDER_SEG_RE = re.compile(
    r"^(?:\{[A-Za-z0-9_.-]+\}|<[A-Za-z0-9_.-]+>)$"
)
_TILDE_PATH_RE = re.compile(r"~[/\\][^\s,;'\")<>]+")
_POSIX_ABS_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\['\"=:]))/(?:home|Users|tmp|var|etc|opt|"
    r"usr|mnt|srv|root|google|Volumes)/[^\s,;'\")<>]+"
)
_MULTI_SEG_POSIX_PATH_RE = re.compile(
    r"(?:(?<=^)|(?<=[\s(\['\"=:]))(?://(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+|"
    r"/(?:[A-Za-z0-9_.-]+/){2,}[A-Za-z0-9_.-]+)"
)
_PRIVATE_HOST_RE = re.compile(
    r"\b[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+"
    r"\.(?:com|org|net|io|dev|app|goog|internal|local|lan|corp|"
    r"cloud|invalid)(?::\d{1,5})?\b"
)
_CAD_FILENAME_RE = re.compile(
    r"\b[A-Za-z0-9_.-]+\.(?:"
    r"sldprt|sldasm|slddrw|step|stp|iges|igs|stl|3mf|"
    r"prt|asm|drw|brd|mcm|sip|dra|psm|catpart|catproduct|"
    r"ipt|iam|f3d|fcstd|dxf|dwg"
    r")(?:\.\d+)?\b",
    re.IGNORECASE,
)
_COORD_BLOB_RE = re.compile(r"(?:-?\d+\.\d+\s*,\s*){4,}-?\d+\.\d+")
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:(?:sk|pk)[-_]|ghp_|gho_|ghu_|ghs_|ghr_|glpat-|"
    r"AIza|AKIA|ASIA|ya29\.|eyJ)[A-Za-z0-9._\-+/=]{8,}\b"
)
_HEX_SECRET_RE = re.compile(r"\b[A-Fa-f0-9]{24,}\b")

_SANITIZE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_VERSION_INT_RE = re.compile(r"\d+")
_TOKEN_SPLIT_RE = re.compile(r"[A-Za-z0-9_]+")
_RANGE_CLAUSE_RE = re.compile(r"^(<=|>=|==|!=|<|>)\s*([0-9]+(?:\.[0-9]+)*)$")

_BUILD_LOCKS_GUARD = threading.Lock()
_BUILD_LOCKS: dict[str, threading.Lock] = {}

_FALLBACK_CACHE_LOCK = threading.Lock()
_FALLBACK_CACHE_DIRS: dict[str, pathlib.Path] = {}

_WINDOWS_DRIVE_PATH_RE = re.compile(r"^[A-Za-z]:[/\\]")
_TRACEBACK_BOILERPLATE_TOKENS: frozenset[str] = frozenset({
    "traceback",
    "most",
    "recent",
    "call",
    "last",
    "file",
    "line",
    "in",
    "module",
    "object",
    "has",
    "no",
    "attribute",
    "error",
    "type",
})

# Generic English, exception, traceback, and bare suite/namespace tokens that
# must never by themselves trigger a hint match across unrelated errors.
_HINT_STOPWORDS: frozenset[str] = _TRACEBACK_BOILERPLATE_TOKENS | frozenset({
    "the",
    "and",
    "for",
    "not",
    "use",
    "with",
    "from",
    "that",
    "this",
    "are",
    "was",
    "were",
    "been",
    "have",
    "had",
    "does",
    "did",
    "can",
    "will",
    "may",
    "must",
    "into",
    "only",
    "also",
    "then",
    "when",
    "where",
    "than",
    "never",
    "always",
    "instead",
    "pass",
    "passing",
    "return",
    "returns",
    "returned",
    "expecting",
    "expected",
    "found",
    "first",
    "second",
    "invalid",
    "missing",
    "cannot",
    "unknown",
    "none",
    "true",
    "false",
    "null",
    "zero",
    "one",
    "two",
    "all",
    "any",
    "new",
    "set",
    "get",
    "add",
    "of",
    "to",
    "on",
    "or",
    "by",
    "as",
    "an",
    "at",
    "be",
    "is",
    "it",
    "if",
    "so",
    "do",
    "up",
    "out",
    "via",
    "per",
    "attributeerror",
    "typeerror",
    "valueerror",
    "nameerror",
    "runtimeerror",
    "keyerror",
    "indexerror",
    "exception",
    "nxexception",
    "com_error",
    "pywintypes",
    "nonetype",
    "missing_attr",
    "missing_name",
    "wrong_args",
    "wrong_type",
    "null_attr_chain",
    "not_callable_property",
    "com_unknown_name",
    "com_property_cannot_be_set",
    "com_bad_args",
    "skill_undef_fn",
    "skill_bad_attr",
    "arg",
    "args",
    "kwargs",
    "param",
    "params",
    "parameter",
    "method",
    "function",
    "property",
    "class",
    "commit",
    "create",
    "string",
    "str",
    "int",
    "float",
    "bool",
    "list",
    "tuple",
    "dict",
    "self",
    "val",
    "value",
    "py",
    "exec",
    "data",
    "path",
    "code",
    "script",
    "nx",
    "nxopen",
    "features",
    "uf",
    "modl",
    "solidworks",
    "sw",
    "creo",
    "pfcls",
    "allegro",
    "skill",
    "build123d",
    "cadquery",
    "cq",
    "ocp",
    "2412",
    "24",
    "33",
    "10",
    "08",
})

_PACK_CACHE_LOCK = threading.Lock()
_PACK_CACHE: dict[str, tuple[tuple[int, int], tuple[dict[str, Any], ...]]] = {}


CAD_API_LOOKUP_TOOL_SCHEMA: Mapping[str, Any] = types.MappingProxyType({
    "name": "cad_api_lookup",
    "description": (
        "Looks up exact CAD/EDA API symbols, signatures, vendor sample "
        "references, and version-verified gotcha hints from the local "
        "machine index and shipped verified hints pack. Supported suites ONLY: "
        "creo, solidworks, nx, allegro, build123d, cadquery (for Fusion/"
        "Autodesk use autodesk_execute_fusion_mcp(action='query_help_mcp'); "
        "for other tools consult their matching gemcad-* skill)."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "suite": {
                "type": "string",
                "enum": list(SUPPORTED_SUITES),
                "description": (
                    "Target CAD/EDA suite (must be one of: creo, solidworks, "
                    "nx, allegro, build123d, or cadquery)."
                ),
            },
            "query": {
                "type": "string",
                "description": (
                    "Symbol name, class/interface, method fragment, or "
                    "error message to look up."
                ),
            },
            "version": {
                "type": "string",
                "description": (
                    "Optional CAD version string (defaults to active "
                    "session or environment version)."
                ),
            },
            "limit": {
                "type": "integer",
                "description": (
                    "Maximum symbol matches to consider (default 5, max 10)."
                ),
            },
            "include_samples": {
                "type": "boolean",
                "description": (
                    "Include indexed vendor sample references (default true)."
                ),
            },
            "refresh": {
                "type": "boolean",
                "description": (
                    "If true, bypass in-memory hint pack cache and reload "
                    "from disk (default false)."
                ),
            },
        },
        "required": ["suite", "query"],
    },
})


@dataclasses.dataclass(frozen=True)
class SymbolRecord:
  """One indexed CAD/EDA API symbol or vendor sample reference.

  Attributes:
    symbol: Fully qualified symbol or sample identifier.
    parent: Enclosing class, interface, module, or sample group.
    kind: Symbol category (`method`, `func`, `enum`, `class`, or `sample`).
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


def normalize_suite(raw_suite: str) -> str:
  """Normalizes a suite or adapter name to a canonical supported suite.

  Args:
    raw_suite: Raw suite or adapter name.

  Returns:
    Canonical suite name from `SUPPORTED_SUITES`, or empty string if unknown.
  """
  cleaned = (raw_suite or "").strip().lower()
  if not cleaned:
    return ""
  return _SUITE_ALIASES.get(cleaned, "")


def _get_build_lock(key: str) -> threading.Lock:
  with _BUILD_LOCKS_GUARD:
    lock = _BUILD_LOCKS.get(key)
    if lock is None:
      lock = threading.Lock()
      _BUILD_LOCKS[key] = lock
    return lock


def _sanitize_version_segment(version: str) -> str:
  cleaned = _SANITIZE_FILENAME_RE.sub("_", (version or "").strip()).strip("_")
  cleaned = cleaned.replace("..", "_")
  return (cleaned or "unknown")[:48]


def _sanitize_suite_segment(suite: str) -> str:
  """Returns a safe single-path-segment suite key for local cache filenames."""
  canon = normalize_suite(suite)
  if canon:
    return canon
  cleaned = _SANITIZE_FILENAME_RE.sub("_", (suite or "").strip().lower()).strip(
      "._"
  )
  cleaned = cleaned.replace("..", "_")
  return (cleaned or "unknown")[:32]


def _host_hash8(host_id: str | None = None) -> str:
  raw_host = (host_id or "").strip() or socket.gethostname() or "local"
  return hashlib.sha256(raw_host.encode("utf-8")).hexdigest()[:8]


def resolve_cache_dir(
    cache_dir: str | os.PathLike[str] | None = None,
) -> pathlib.Path:
  r"""Resolves and ensures the user-writable local API index cache directory.

  Args:
    cache_dir: Optional explicit cache directory path. When `None`, resolves
      `$GEMCAD_API_INDEX_CACHE_DIR`, `%LOCALAPPDATA%\gemcad\api_index` on
      Windows, or `$XDG_CACHE_HOME/gemcad/api_index` (fallback
      `~/.cache/gemcad/api_index`) on POSIX.

  Returns:
    Path to the created user-writable cache directory.
  """
  if cache_dir is not None:
    target = pathlib.Path(cache_dir)
  else:
    env_override = os.environ.get("GEMCAD_API_INDEX_CACHE_DIR", "").strip()
    if env_override:
      target = pathlib.Path(env_override)
    elif os.name == "nt":
      local_app = os.environ.get("LOCALAPPDATA", "").strip()
      if local_app:
        target = pathlib.Path(local_app) / "gemcad" / "api_index"
      else:
        target = pathlib.Path(tempfile.gettempdir()) / "gemcad_api_index"
    else:
      xdg_cache = os.environ.get("XDG_CACHE_HOME", "").strip()
      if xdg_cache:
        base = pathlib.Path(xdg_cache)
      else:
        base = pathlib.Path.home() / ".cache"
      target = base / "gemcad" / "api_index"

  if os.name != "nt":
    target_key = str(target)
    if registry is not None:
      try:
        ensured = registry.ensure_owner_only_dir(
            target_key,
            fallback_prefix="gemcad_api_index_",
            allow_fallback=False,
        )
        return pathlib.Path(ensured)
      except OSError:
        with _FALLBACK_CACHE_LOCK:
          existing = _FALLBACK_CACHE_DIRS.get(target_key)
          if existing is not None and existing.is_dir():
            return existing
          fallback = pathlib.Path(tempfile.mkdtemp(prefix="gemcad_api_index_"))
          os.chmod(fallback, 0o700)
          _FALLBACK_CACHE_DIRS[target_key] = fallback
          return fallback
    try:
      if target.is_symlink():
        raise PermissionError(f"Refusing symlink cache directory: {target}")
      target.mkdir(mode=0o700, parents=True, exist_ok=True)
      st = os.lstat(target)
      if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Cache path is not a directory: {target}")
      if hasattr(os, "getuid") and int(st.st_uid) != int(os.getuid()):
        raise PermissionError(f"Cache directory {target} owned by another uid")
      os.chmod(target, 0o700)
      return target
    except OSError:
      with _FALLBACK_CACHE_LOCK:
        existing = _FALLBACK_CACHE_DIRS.get(target_key)
        if existing is not None and existing.is_dir():
          return existing
        fallback = pathlib.Path(tempfile.mkdtemp(prefix="gemcad_api_index_"))
        os.chmod(fallback, 0o700)
        _FALLBACK_CACHE_DIRS[target_key] = fallback
        return fallback

  target.mkdir(parents=True, exist_ok=True)
  return target


def compute_binary_fingerprint(
    suite: str,
    version: str,
    binary_paths: Sequence[str | os.PathLike[str]] = (),
    package_versions: Mapping[str, str] | None = None,
) -> str:
  """Computes a SHA-256 cache-invalidation fingerprint for a CAD installation.

  Args:
    suite: Canonical CAD/EDA suite name.
    version: CAD/EDA version string.
    binary_paths: Primary binary or typelib paths whose size and mtime trigger
      re-indexing when upgraded.
    package_versions: Optional mapping of Python package names to versions.

  Returns:
    64-character lowercase hex SHA-256 digest.
  """
  file_entries: list[list[Any]] = []
  for raw_path in sorted(str(p) for p in binary_paths):
    abs_path = os.path.abspath(raw_path)
    try:
      st = os.stat(abs_path)
      file_entries.append([abs_path, int(st.st_size), int(st.st_mtime_ns)])
    except OSError:
      file_entries.append([abs_path, -1, -1])

  pkg_entries = (
      sorted((str(k), str(v)) for k, v in package_versions.items())
      if package_versions
      else []
  )
  payload = {
      "schema": SCHEMA_VERSION,
      "suite": normalize_suite(suite) or (suite or "").strip().lower(),
      "version": (version or "").strip(),
      "files": file_entries,
      "packages": pkg_entries,
  }
  encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
      "utf-8"
  )
  return hashlib.sha256(encoded).hexdigest()


def compute_remote_binary_fingerprint(
    suite: str,
    version: str,
    *,
    remote_host: str = "",
    binary_entries: Sequence[Sequence[Any]] = (),
    package_versions: Mapping[str, str] | None = None,
) -> str:
  """Computes a SHA-256 fingerprint from remote Windows binary stat entries.

  Args:
    suite: Canonical CAD/EDA suite name.
    version: CAD/EDA version string detected on the remote host.
    remote_host: Remote Windows host identifier.
    binary_entries: Sequence of `[path, size, mtime_ns]` entries collected on
      the remote Windows host.
    package_versions: Optional mapping of Python package versions.

  Returns:
    64-character lowercase hex SHA-256 digest.
  """
  norm_entries = sorted(
      [
          [str(item[0]), int(item[1]), int(item[2])]
          for item in binary_entries
          if isinstance(item, (list, tuple)) and len(item) >= 3
      ],
      key=lambda row: row[0],
  )
  pkg_entries = (
      sorted((str(k), str(v)) for k, v in package_versions.items())
      if package_versions
      else []
  )
  payload = {
      "schema": SCHEMA_VERSION,
      "suite": normalize_suite(suite) or (suite or "").strip().lower(),
      "version": (version or "").strip(),
      "remote_host": (remote_host or "").strip().lower(),
      "files": norm_entries,
      "packages": pkg_entries,
  }
  encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
      "utf-8"
  )
  return hashlib.sha256(encoded).hexdigest()


def _replace_non_generic_cad_filename(match: re.Match[str]) -> str:
  token = match.group(0)
  if token.lower() in _GENERIC_CAD_FILENAMES:
    return token
  return "<part_file>"


def _is_placeholder_only_url(url_text: str) -> bool:
  """Returns True when every non-empty authority/path part is a placeholder."""
  rest = url_text.split("://", 1)[1] if "://" in url_text else ""
  if not rest or any(ch in rest for ch in ("@", "?", "#", "%", ":", ";")):
    return False
  segments = [seg for seg in rest.split("/") if seg]
  return bool(segments) and all(
      _URL_PLACEHOLDER_SEG_RE.fullmatch(seg) for seg in segments
  )


def _replace_non_placeholder_url(match: re.Match[str]) -> str:
  raw = match.group(0)
  return raw if _is_placeholder_only_url(raw) else "<url>"


def contains_pii_or_sensitive_data(text: str) -> list[str]:
  """Detects PII, user paths, part names, UUIDs, or geometry blobs in text.

  Args:
    text: Input string to audit.

  Returns:
    Sorted list of violation category names (empty when clean).
  """
  if not text:
    return []
  violations: set[str] = set()
  for url_match in _URL_RE.finditer(text):
    if not _is_placeholder_only_url(url_match.group(0)):
      violations.add("url")
      break
  if _UUID_RE.search(text):
    violations.add("uuid")
  if _EMAIL_RE.search(text):
    violations.add("email")
  if _IPV4_RE.search(text):
    violations.add("ipv4")
  if _WINDOWS_PATH_RE.search(text):
    violations.add("windows_path")
  if _TILDE_PATH_RE.search(text):
    violations.add("tilde_path")
  if _POSIX_ABS_PATH_RE.search(text) or _MULTI_SEG_POSIX_PATH_RE.search(text):
    violations.add("posix_path")
  if _PRIVATE_HOST_RE.search(text):
    violations.add("private_hostname")
  for cad_match in _CAD_FILENAME_RE.finditer(text):
    if cad_match.group(0).lower() not in _GENERIC_CAD_FILENAMES:
      violations.add("part_filename")
      break
  if _COORD_BLOB_RE.search(text):
    violations.add("coordinate_blob")
  if _SECRET_TOKEN_RE.search(text) or _HEX_SECRET_RE.search(text):
    violations.add("secret_token")
  return sorted(violations)


def scrub_text(text: str) -> str:
  """Strips file paths, part names, UUIDs, emails, and geometry blobs.

  Args:
    text: Raw hint or diagnostic string.

  Returns:
    Privacy-scrubbed string safe for storage and display.
  """
  if not text:
    return ""
  out = _URL_RE.sub(_replace_non_placeholder_url, text)
  out = _UUID_RE.sub("<uuid>", out)
  out = _EMAIL_RE.sub("<email>", out)
  out = _SECRET_TOKEN_RE.sub("<redacted>", out)
  out = _HEX_SECRET_RE.sub("<redacted>", out)
  out = _WINDOWS_PATH_RE.sub("<path>", out)
  out = _TILDE_PATH_RE.sub("<path>", out)
  out = _POSIX_ABS_PATH_RE.sub("<path>", out)
  out = _MULTI_SEG_POSIX_PATH_RE.sub("<path>", out)
  out = _IPV4_RE.sub("<ip>", out)
  out = _PRIVATE_HOST_RE.sub("<host>", out)
  out = _CAD_FILENAME_RE.sub(_replace_non_generic_cad_filename, out)
  out = _COORD_BLOB_RE.sub("<coords>", out)
  return out


def validate_hint_record(
    hint: Mapping[str, Any],
    *,
    strict: bool = True,
) -> tuple[bool, list[str]]:
  """Validates a crowdsourced hint record's schema and privacy hygiene.

  Args:
    hint: Candidate hint dictionary.
    strict: When True, rejects any hint containing PII or sensitive patterns.

  Returns:
    Tuple `(is_valid, reasons)` where `reasons` is empty when valid.
  """
  reasons: list[str] = []
  if not isinstance(hint, Mapping):
    return False, ["hint_not_mapping"]

  for field in _REQUIRED_HINT_FIELDS:
    val = hint.get(field)
    if not isinstance(val, str) or not val.strip():
      reasons.append(f"missing_{field}")

  suite_val = str(hint.get("suite") or "").strip().lower()
  if suite_val and suite_val not in _SUPPORTED_SUITE_SET:
    reasons.append(f"unsupported_suite:{suite_val}")

  req_syms = hint.get("required_symbols")
  if req_syms is not None and not isinstance(req_syms, (list, tuple)):
    reasons.append("invalid_required_symbols")

  alias_fps = hint.get("alias_fingerprints")
  if alias_fps is not None and (
      not isinstance(alias_fps, (list, tuple))
      or not all(isinstance(item, str) for item in alias_fps)
  ):
    reasons.append("invalid_alias_fingerprints")

  if strict:
    for key, val in hint.items():
      if isinstance(val, str):
        pii = contains_pii_or_sensitive_data(val)
        for tag in pii:
          reasons.append(f"pii:{key}:{tag}")
      elif isinstance(val, (list, tuple)):
        for item in val:
          if isinstance(item, str):
            pii = contains_pii_or_sensitive_data(item)
            for tag in pii:
              reasons.append(f"pii:{key}:{tag}")

  return not reasons, sorted(set(reasons))


def scrub_hint_record(hint: Mapping[str, Any]) -> dict[str, Any]:
  """Returns a privacy-scrubbed copy of a hint record.

  Args:
    hint: Raw hint mapping.

  Returns:
    Dictionary with all string fields scrubbed via `scrub_text`.
  """
  out: dict[str, Any] = {}
  for key, val in hint.items():
    if isinstance(val, str):
      out[key] = scrub_text(val)
    elif isinstance(val, (list, tuple)):
      out[key] = [
          scrub_text(item) if isinstance(item, str) else item for item in val
      ]
    else:
      out[key] = val
  return out


def _parse_version_tuple(version_str: str) -> tuple[int, ...]:
  nums = _VERSION_INT_RE.findall(version_str or "")
  return tuple(int(n) for n in nums[:4])


def _compare_version_tuples(lhs: tuple[int, ...], rhs: tuple[int, ...]) -> int:
  max_len = max(len(lhs), len(rhs))
  padded_l = lhs + (0,) * (max_len - len(lhs))
  padded_r = rhs + (0,) * (max_len - len(rhs))
  if padded_l < padded_r:
    return -1
  if padded_l > padded_r:
    return 1
  return 0


def _version_in_range(target_version: str, version_range: str) -> bool:
  """Returns True when `target_version` satisfies all `version_range` clauses."""
  if not target_version or not version_range:
    return False
  target_tuple = _parse_version_tuple(target_version)
  if not target_tuple:
    return False
  clauses = [c.strip() for c in version_range.split(",") if c.strip()]
  if not clauses:
    return False
  for clause in clauses:
    m = _RANGE_CLAUSE_RE.match(clause)
    if not m:
      return False
    op, bound_str = m.group(1), m.group(2)
    bound_tuple = _parse_version_tuple(bound_str)
    cmp_val = _compare_version_tuples(target_tuple, bound_tuple)
    if op == ">=" and cmp_val < 0:
      return False
    if op == ">" and cmp_val <= 0:
      return False
    if op == "<=" and cmp_val > 0:
      return False
    if op == "<" and cmp_val >= 0:
      return False
    if op == "==" and cmp_val != 0:
      return False
    if op == "!=" and cmp_val == 0:
      return False
  return True


def match_version(
    hint_version: str,
    hint_range: str,
    target_version: str,
) -> tuple[str, float]:
  """Scores how closely a hint's version matches the target CAD version.

  Args:
    hint_version: Primary version tag on the hint (e.g. `"2412"`, `"33.5"`).
    hint_range: Optional version range expression (e.g. `">=2406,<2600"`).
    target_version: Active CAD version string, or empty if unknown.

  Returns:
    Tuple `(version_match_label, boost_score)`.
  """
  t_clean = (target_version or "").strip()
  h_clean = (hint_version or "").strip()
  if not t_clean:
    return "unversioned", 0.2
  if not h_clean or h_clean == "*":
    if hint_range:
      if _version_in_range(t_clean, hint_range):
        return "family_verified", 1.0
      if _parse_version_tuple(t_clean):
        return "out_of_range", -10.0
    return "unversioned", 0.2

  if t_clean.lower() == h_clean.lower():
    return "exact", 2.0

  t_tuple = _parse_version_tuple(t_clean)
  h_tuple = _parse_version_tuple(h_clean)
  if hint_range and t_tuple:
    if not _version_in_range(t_clean, hint_range):
      return "out_of_range", -10.0

  if t_tuple and h_tuple:
    if t_tuple == h_tuple:
      return "exact", 2.0
    # E.g. hint="33" matching target="33.5.0" or hint="10.0" matching "10.0.4.0"
    if len(h_tuple) < len(t_tuple) and t_tuple[: len(h_tuple)] == h_tuple:
      return "exact", 2.0
    if hint_range and _version_in_range(t_clean, hint_range):
      return "family_verified", 1.0
    if t_tuple[0] == h_tuple[0]:
      return "adjacent", 0.6
    return "adjacent", 0.1

  if hint_range and _version_in_range(t_clean, hint_range):
    return "family_verified", 1.0
  return "adjacent", 0.1


def _build_safe_fts_query(raw_query: str) -> str:
  """Converts arbitrary query text into a safe SQLite FTS5 prefix expression."""
  tokens = _TOKEN_SPLIT_RE.findall(raw_query or "")
  seen: set[str] = set()
  unique_tokens: list[str] = []
  for tok in tokens:
    low = tok.lower()
    if len(low) < 2 or low in seen:
      continue
    seen.add(low)
    unique_tokens.append(low)
  if len(unique_tokens) > 8:
    filtered = [
        t for t in unique_tokens if t not in _TRACEBACK_BOILERPLATE_TOKENS
    ]
    if filtered:
      unique_tokens = filtered[-8:]
    else:
      unique_tokens = unique_tokens[-8:]
  if not unique_tokens:
    return ""
  return " OR ".join(f'"{tok}"*' for tok in unique_tokens)


def _sqlite_readonly_uri(db_path: pathlib.Path) -> str:
  """Builds a percent-escaped SQLite read-only `file:` URI for `db_path`."""
  raw = os.fspath(db_path)
  if (
      os.name == "nt"
      or raw.startswith(("\\\\", "//?/"))
      or _WINDOWS_DRIVE_PATH_RE.match(raw)
  ):
    if os.name == "nt":
      with contextlib.suppress(OSError):
        raw = str(pathlib.Path(raw).resolve())
    cleaned = raw
    if cleaned.startswith("\\\\?\\UNC\\"):
      cleaned = "\\\\" + cleaned[len("\\\\?\\UNC\\") :]
    elif cleaned.startswith("\\\\?\\"):
      cleaned = cleaned[len("\\\\?\\") :]
    uri = pathlib.PureWindowsPath(cleaned).as_uri()
    parsed = urllib_parse.urlsplit(uri)
    if parsed.netloc:
      uri = urllib_parse.urlunsplit(
          ("file", "", f"/{parsed.netloc}{parsed.path}", "", "")
      )
    return f"{uri}?mode=ro"
  uri = db_path.resolve().as_uri()
  return f"{uri}?mode=ro"


def _remove_sqlite_files(base_path: pathlib.Path) -> None:
  """Removes a SQLite file and any WAL/SHM/journal sidecars if present."""
  for suffix in ("", "-wal", "-shm", "-journal"):
    cand = pathlib.Path(f"{base_path}{suffix}")
    with contextlib.suppress(OSError):
      if cand.exists():
        cand.unlink()


def _backup_sqlite_snapshot(
    src_path: pathlib.Path, dst_path: pathlib.Path, *, timeout_s: float = 2.0
) -> None:
  """Copies `src_path` into `dst_path` using SQLite's online backup API."""
  deadline = time.monotonic() + max(0.1, timeout_s)

  def _progress(status: int, remaining: int, total: int) -> None:
    del remaining, total
    if status in (5, 6) and time.monotonic() >= deadline:
      raise sqlite3.OperationalError(f"SQLite backup to {dst_path} timed out")

  with contextlib.closing(
      sqlite3.connect(str(src_path), timeout=timeout_s)
  ) as src:
    with contextlib.closing(
        sqlite3.connect(str(dst_path), timeout=timeout_s)
    ) as dst:
      dst.execute("PRAGMA journal_mode=WAL").fetchall()
      src.backup(dst, sleep=0.05, progress=_progress)


def _escape_like_pattern(value: str) -> str:
  r"""Escapes `%`, `_`, and `\` for SQLite `LIKE ... ESCAPE '\'` queries."""
  return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


class LocalIndexStore:
  """Manages version-keyed SQLite FTS5 symbol caches on local disk."""

  def __init__(
      self,
      cache_dir: str | os.PathLike[str] | None = None,
      host_id: str | None = None,
  ) -> None:
    """Initializes the local index store.

    Args:
      cache_dir: Optional directory for SQLite index files. When `None`,
        resolves the default user-writable cache directory lazily.
      host_id: Optional host identifier used for cache file keying. When `None`,
        uses the local machine hostname.
    """
    self._cache_dir_override = cache_dir
    self._host_id = host_id

  def cache_dir(self) -> pathlib.Path:
    """Returns the resolved user-writable cache directory."""
    return resolve_cache_dir(self._cache_dir_override)

  def db_path_for(self, suite: str, version: str = "") -> pathlib.Path:
    """Returns the SQLite cache path for `(suite, version, host)`."""
    canon_suite = _sanitize_suite_segment(suite)
    ver_seg = _sanitize_version_segment(version)
    h8 = _host_hash8(self._host_id)
    return self.cache_dir() / f"{canon_suite}__{ver_seg}__{h8}.sqlite3"

  def read_meta(self, db_path: pathlib.Path) -> dict[str, str] | None:
    """Reads the `meta` key-value table from a local index SQLite file.

    Args:
      db_path: Path to the SQLite index file.

    Returns:
      Dictionary of metadata strings, or `None` if the file is missing or
      unreadable.
    """
    if not db_path.is_file():
      return None
    try:
      uri = _sqlite_readonly_uri(db_path)
      with contextlib.closing(
          sqlite3.connect(uri, uri=True, timeout=0.5)
      ) as conn:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
      return {str(k): str(v) for k, v in rows}
    except (sqlite3.Error, OSError, ValueError):
      return None

  def is_valid_index(
      self,
      suite: str,
      version: str = "",
      *,
      expected_fingerprint: str = "",
  ) -> bool:
    """Returns True if a valid local index exists and matches `fingerprint`."""
    db_path = self.db_path_for(suite, version)
    meta = self.read_meta(db_path)
    if meta is None:
      return False
    if meta.get("schema_version") != SCHEMA_VERSION:
      return False
    if expected_fingerprint and meta.get("fingerprint") != expected_fingerprint:
      return False
    return True

  def write_index(
      self,
      suite: str,
      version: str,
      records: Sequence[SymbolRecord],
      *,
      fingerprint: str = "",
      remote_host: str = "",
  ) -> pathlib.Path:
    """Atomically builds and swaps a local SQLite FTS5 symbol index.

    Builds into a sibling temp file, runs `PRAGMA integrity_check`, closes the
    database, and atomically replaces the target path with `os.replace`.

    Args:
      suite: Canonical CAD/EDA suite name.
      version: CAD/EDA version string.
      records: Sequence of `SymbolRecord` entries to index.
      fingerprint: Optional binary/package invalidation fingerprint.
      remote_host: Optional paired remote Windows host identifier when this
        index was extracted remotely.

    Returns:
      Path to the atomically swapped SQLite cache file.
    """
    canon_suite = _sanitize_suite_segment(suite)
    target_path = self.db_path_for(canon_suite, version)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    lock = _get_build_lock(str(target_path))

    with lock:
      tmp_name = f"{target_path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex[:8]}"
      tmp_path = target_path.parent / tmp_name
      try:
        conn = sqlite3.connect(str(tmp_path), timeout=5.0)
        try:
          conn.execute("PRAGMA journal_mode=OFF")
          conn.execute("PRAGMA synchronous=NORMAL")
          conn.execute(
              "CREATE TABLE meta (  key TEXT PRIMARY KEY,  value TEXT NOT NULL)"
          )
          conn.execute(
              "CREATE TABLE symbols_data ("
              "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
              "  symbol TEXT NOT NULL,"
              "  leaf_lower TEXT NOT NULL,"
              "  parent TEXT NOT NULL,"
              "  kind TEXT NOT NULL,"
              "  signature TEXT NOT NULL,"
              "  doc_snippet TEXT NOT NULL,"
              "  source_path TEXT NOT NULL,"
              "  is_sample INTEGER NOT NULL DEFAULT 0"
              ")"
          )
          conn.execute(
              "CREATE INDEX idx_symbols_lower ON symbols_data(lower(symbol))"
          )
          conn.execute(
              "CREATE INDEX idx_symbols_leaf_lower ON symbols_data(leaf_lower)"
          )
          conn.execute(
              "CREATE VIRTUAL TABLE symbols_fts USING fts5("
              "  symbol, parent, kind, signature, doc_snippet,"
              "  content='symbols_data', content_rowid='id'"
              ")"
          )
          meta_rows = [
              ("schema_version", SCHEMA_VERSION),
              ("suite", canon_suite),
              ("version", (version or "").strip()),
              ("host_hash8", _host_hash8(self._host_id)),
              ("fingerprint", fingerprint),
              ("built_at", str(int(time.time()))),
          ]
          if (remote_host or "").strip():
            meta_rows.append(("remote_host", remote_host.strip()))
          conn.executemany(
              "INSERT INTO meta(key, value) VALUES (?, ?)", meta_rows
          )

          symbol_rows = [
              (
                  rec.symbol,
                  rec.symbol.rsplit(".", 1)[-1].lower(),
                  rec.parent,
                  rec.kind,
                  rec.signature,
                  rec.doc_snippet,
                  rec.source_path,
                  1 if rec.is_sample else 0,
              )
              for rec in records
          ]
          conn.executemany(
              "INSERT INTO symbols_data("
              "  symbol, leaf_lower, parent, kind, signature, doc_snippet, "
              "  source_path, is_sample"
              ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
              symbol_rows,
          )
          conn.execute(
              "INSERT INTO symbols_fts("
              "  rowid, symbol, parent, kind, signature, doc_snippet"
              ") SELECT id, symbol, parent, kind, signature, doc_snippet "
              "FROM symbols_data"
          )
          check_row = conn.execute("PRAGMA integrity_check").fetchone()
          if not check_row or str(check_row[0]).lower() != "ok":
            raise sqlite3.DatabaseError(
                f"SQLite integrity check failed: {check_row!r}"
            )
          conn.commit()
        finally:
          conn.close()

        if os.name != "nt":
          with contextlib.suppress(OSError):
            os.chmod(tmp_path, 0o600)
        try:
          os.replace(tmp_path, target_path)
        except PermissionError:
          # Windows reader-lock contention fallback: copy via online backup.
          _backup_sqlite_snapshot(tmp_path, target_path)
      finally:
        _remove_sqlite_files(tmp_path)
    return target_path

  def _resolve_readable_db(
      self,
      suite: str,
      version: str = "",
      *,
      expected_fingerprint: str = "",
  ) -> pathlib.Path | None:
    """Finds a valid cached SQLite index for `(suite, version)` or newest."""
    db_path = self.db_path_for(suite, version)
    if self.is_valid_index(
        suite, version, expected_fingerprint=expected_fingerprint
    ):
      return db_path
    # When version is omitted, fall back to the newest valid index for this
    # suite and host (if no fingerprint invalidation was explicitly requested).
    if not (version or "").strip() and not expected_fingerprint:
      canon_suite = _sanitize_suite_segment(suite)
      h8 = _host_hash8(self._host_id)
      pattern = f"{canon_suite}__*__{h8}.sqlite3"
      cache_root = self.cache_dir()
      if cache_root.is_dir():

        def _safe_mtime(path: pathlib.Path) -> float:
          try:
            return path.stat().st_mtime
          except OSError:
            return 0.0

        candidates = sorted(
            cache_root.glob(pattern),
            key=_safe_mtime,
            reverse=True,
        )
        for cand in candidates:
          meta = self.read_meta(cand)
          if meta is not None and meta.get("schema_version") == SCHEMA_VERSION:
            return cand
    return None

  def read_resolved_meta(
      self,
      suite: str,
      version: str = "",
      *,
      expected_fingerprint: str = "",
  ) -> dict[str, str] | None:
    """Returns `meta` from the resolved readable cache DB, or `None`."""
    db_path = self._resolve_readable_db(
        suite, version, expected_fingerprint=expected_fingerprint
    )
    if db_path is None:
      return None
    return self.read_meta(db_path)

  def query_symbols(
      self,
      suite: str,
      query: str,
      *,
      version: str = "",
      limit: int = MAX_MATCHES,
      include_samples: bool = True,
      expected_fingerprint: str = "",
  ) -> list[dict[str, Any]] | None:
    """Queries the local FTS5 index for matching symbols and vendor samples.

    Args:
      suite: Canonical CAD/EDA suite name.
      query: Search string (symbol name, fragment, or error snippet).
      version: Optional CAD version string.
      limit: Maximum number of matches to return.
      include_samples: Whether to include vendor sample records.
      expected_fingerprint: Optional expected installation fingerprint.

    Returns:
      List of match dicts if a valid local index exists, or `None` when no
      valid local index is available.
    """
    db_path = self._resolve_readable_db(
        suite, version, expected_fingerprint=expected_fingerprint
    )
    if db_path is None:
      return None

    eff_limit = max(1, min(int(limit), MAX_LIMIT))
    fts_expr = _build_safe_fts_query(query)
    if not fts_expr:
      return []

    sample_clause = "" if include_samples else " AND d.is_sample = 0"
    results: list[dict[str, Any]] = []
    seen_symbols: set[str] = set()
    try:
      uri = _sqlite_readonly_uri(db_path)
      with contextlib.closing(
          sqlite3.connect(uri, uri=True, timeout=0.5)
      ) as conn:
        sql = (
            "SELECT d.symbol, d.signature, d.kind, d.source_path, d.is_sample "
            "FROM symbols_fts f "
            "JOIN symbols_data d ON d.id = f.rowid "
            f"WHERE symbols_fts MATCH ?{sample_clause} "
            "ORDER BY bm25(symbols_fts) LIMIT ?"
        )
        rows = conn.execute(sql, (fts_expr, eff_limit)).fetchall()
        for sym, sig, kind, src_path, is_sample in rows:
          sym_str = str(sym)
          if sym_str in seen_symbols:
            continue
          seen_symbols.add(sym_str)
          entry: dict[str, Any] = {
              "symbol": sym_str,
              "signature": _truncate_str(str(sig), MAX_SIGNATURE_CHARS),
              "kind": str(kind),
              "verified_in_local_index": True,
          }
          if src_path and (include_samples or not is_sample):
            entry["sample_ref"] = str(src_path)[:120]
          results.append(entry)
    except (sqlite3.Error, OSError, ValueError):
      return None
    return results

  def verify_symbols_batch(
      self,
      suite: str,
      required_symbols: Sequence[str],
      *,
      version: str = "",
      expected_fingerprint: str = "",
  ) -> tuple[bool, set[str]]:
    """Checks a batch of symbols against the local index in a single DB open.

    Args:
      suite: Canonical CAD/EDA suite name.
      required_symbols: All unique symbols to verify.
      version: Optional CAD version string.
      expected_fingerprint: Optional expected installation fingerprint.

    Returns:
      Tuple `(index_present, present_symbols_lower)`. When no valid local index
      exists, returns `(False, set())`.
    """
    db_path = self._resolve_readable_db(
        suite, version, expected_fingerprint=expected_fingerprint
    )
    if db_path is None:
      return False, set()
    unique_reqs = sorted(
        {req.strip().lower() for req in required_symbols if req and req.strip()}
    )
    if not unique_reqs:
      return True, set()

    present: set[str] = set()
    try:
      uri = _sqlite_readonly_uri(db_path)
      with contextlib.closing(
          sqlite3.connect(uri, uri=True, timeout=0.5)
      ) as conn:
        for req_low in unique_reqs:
          leaf = req_low.rsplit(".", 1)[-1]
          escaped = _escape_like_pattern(req_low)
          row = conn.execute(
              "SELECT 1 FROM symbols_data "
              "WHERE leaf_lower = ? "
              "AND (lower(symbol) = ? OR lower(symbol) LIKE ? ESCAPE '\\') "
              "LIMIT 1",
              (leaf, req_low, f"%.{escaped}"),
          ).fetchone()
          if row is not None:
            present.add(req_low)
    except (sqlite3.Error, OSError, ValueError):
      return False, set()
    return True, present

  def verify_symbols_exist(
      self,
      suite: str,
      required_symbols: Sequence[str],
      *,
      version: str = "",
      expected_fingerprint: str = "",
  ) -> tuple[bool, list[str]]:
    """Checks whether all `required_symbols` exist in the local index.

    Args:
      suite: Canonical CAD/EDA suite name.
      required_symbols: Symbols required by a crowdsourced hint.
      version: Optional CAD version string.
      expected_fingerprint: Optional expected installation fingerprint.

    Returns:
      Tuple `(index_present, missing_symbols)`. When no valid local index
      exists, returns `(False, [])`.
    """
    index_present, present_lower = self.verify_symbols_batch(
        suite,
        required_symbols,
        version=version,
        expected_fingerprint=expected_fingerprint,
    )
    if not index_present:
      return False, []
    missing = [
        req
        for req in required_symbols
        if req.strip() and req.strip().lower() not in present_lower
    ]
    return True, missing


def _default_pack_path() -> pathlib.Path:
  """Resolves the bundled `cad_api_hints_pack.json` across Blaze and zip."""
  pack_name = "cad_api_hints_pack.json"
  # Check logical (non-symlink-dereferenced) path first so Bazel/Forge runfiles
  # symlinks keep sibling `data/` files visible.
  candidates = [
      pathlib.Path(os.path.abspath(__file__)).parent / "data" / pack_name,
      pathlib.Path(__file__).resolve().parent / "data" / pack_name,
  ]
  for env_key in ("TEST_SRCDIR", "PYTHON_RUNFILES"):
    rf_root = os.environ.get(env_key, "").strip()
    if rf_root:
      candidates.append(
          pathlib.Path(rf_root)
          / "learning"
          / "gemini"
          / "infotasks"
          / "physical_engineering"
          / "gemcad"
          / "data"
          / pack_name
      )
  for cand in candidates:
    if cand.is_file():
      return cand
  return candidates[0]


def load_shipped_hints_pack(
    pack_path: str | os.PathLike[str] | None = None,
    *,
    refresh: bool = False,
) -> tuple[dict[str, Any], ...]:
  """Loads and privacy-scrubs the shipped `cad_api_hints_pack.json`.

  Fails open to an empty tuple if the file is missing or malformed.

  Args:
    pack_path: Optional override path to the JSON pack.
    refresh: When True, bypasses the in-memory mtime cache.

  Returns:
    Tuple of validated, privacy-scrubbed hint dicts.
  """
  resolved = (
      pathlib.Path(pack_path) if pack_path is not None else _default_pack_path()
  )
  key = str(resolved)
  try:
    st = resolved.stat()
    sig = (int(st.st_mtime_ns), int(st.st_size))
  except OSError:
    return ()

  if not refresh:
    with _PACK_CACHE_LOCK:
      cached = _PACK_CACHE.get(key)
      if cached is not None and cached[0] == sig:
        return cached[1]

  try:
    raw_obj = json.loads(resolved.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return ()

  raw_hints = (
      raw_obj.get("hints", [])
      if isinstance(raw_obj, Mapping)
      else (raw_obj if isinstance(raw_obj, list) else [])
  )
  cleaned: list[dict[str, Any]] = []
  for item in raw_hints:
    if not isinstance(item, Mapping):
      continue
    if str(item.get("status", "active")).strip().lower() != "active":
      continue
    scrubbed = scrub_hint_record(item)
    ok, _ = validate_hint_record(scrubbed, strict=True)
    if ok:
      cleaned.append(scrubbed)

  result = tuple(cleaned)
  with _PACK_CACHE_LOCK:
    _PACK_CACHE[key] = (sig, result)
  return result


def _load_cached_overlay_hints(
    suite: str,
    store: LocalIndexStore,
) -> tuple[dict[str, Any], ...]:
  """Loads optional pre-cached corp overlay hints (zero network, fail-open)."""
  if corp_overlay is not None and corp_overlay.is_external_mode():
    return ()
  overlay_path = store.cache_dir() / "overlays" / f"overlay_{suite}.json"
  if not overlay_path.is_file():
    return ()
  return load_shipped_hints_pack(overlay_path)


def _extract_distinctive_tokens(text: str) -> set[str]:
  """Extracts lowercase identifier tokens excluding boilerplate stopwords."""
  return {
      tok
      for tok in _TOKEN_SPLIT_RE.findall((text or "").lower())
      if len(tok) >= 2 and tok not in _HINT_STOPWORDS
  }


_SINGLE_COLON_PREFIX_RE = re.compile(r"(?<!:):(?!:)")
_SYMBOL_SEGMENT_SPLIT_RE = re.compile(r"\.|::")


def _strip_fingerprint_prefix(text: str) -> str:
  """Strips a single `suite:`/`hresult:` prefix while preserving C++ `::`."""
  parts = _SINGLE_COLON_PREFIX_RE.split(text, maxsplit=1)
  return parts[1].strip() if len(parts) == 2 else text


def _extract_symbol_leaf_tokens(symbol_text: str) -> set[str]:
  """Extracts the most specific leaf token from a dotted or colon symbol."""
  cleaned = (symbol_text or "").strip().lower()
  if not cleaned:
    return set()
  core = _strip_fingerprint_prefix(cleaned)
  segments = [seg for seg in _SYMBOL_SEGMENT_SPLIT_RE.split(core) if seg]
  for seg in reversed(segments):
    tokens = _extract_distinctive_tokens(seg)
    if tokens:
      return tokens
  return _extract_distinctive_tokens(core)


def _is_ident_char(ch: str) -> bool:
  return ch.isalnum() or ch == "_"


def _contains_bounded(needle: str, haystack: str) -> bool:
  """Matches dotted `obj.member` fingerprints on identifier boundaries.

  Non-dotted prefix fingerprints (such as `axlCns` matching
  `axlCNSEcsetValueGet` or `axlDBTransaction` matching
  `axlDBTransactionRollback`) use standard substring matching so intentional
  API-family prefixes continue to match.

  Args:
    needle: Lowercase fingerprint or symbol substring to search for.
    haystack: Lowercase error or lookup query text.

  Returns:
    True if `needle` matches `haystack` respecting dotted member boundaries.
  """
  if not needle or not haystack:
    return False
  if "." not in needle:
    return needle in haystack
  check_left = _is_ident_char(needle[0])
  check_right = _is_ident_char(needle[-1])
  start = 0
  nlen = len(needle)
  hlen = len(haystack)
  while True:
    idx = haystack.find(needle, start)
    if idx < 0:
      return False
    left_ok = (
        not check_left or idx == 0 or not _is_ident_char(haystack[idx - 1])
    )
    end_idx = idx + nlen
    right_ok = (
        not check_right
        or end_idx == hlen
        or not _is_ident_char(haystack[end_idx])
    )
    if left_ok and right_ok:
      return True
    start = idx + 1


def _score_fingerprint_against_query(
    fp: str,
    q_low: str,
    q_tokens: set[str],
    req_tokens: set[str],
    prose_tokens: set[str],
    *,
    strict_error_match: bool = False,
) -> float:
  """Scores one fingerprint string against a lowercase error/lookup query."""
  fp_core = _strip_fingerprint_prefix(fp)
  if fp and len(fp) >= 4 and _contains_bounded(fp, q_low):
    return 2.75 if fp.startswith(".") else 3.0
  if fp_core and len(fp_core) >= 4 and _contains_bounded(fp_core, q_low):
    if fp_core.startswith("."):
      return 2.7
    prefix_parts = _SINGLE_COLON_PREFIX_RE.split(fp, maxsplit=1)
    if (
        len(prefix_parts) == 2
        and prefix_parts[0].strip() in _SUPPORTED_SUITE_SET
    ):
      return 3.0 if "." in fp_core else 2.95
    return 2.8
  if (
      not strict_error_match
      and len(q_low) >= 4
      and q_low not in _HINT_STOPWORDS
      and fp
      and q_low in fp
  ):
    return 2.6

  if not q_tokens:
    return 0.0

  fp_tokens = _extract_distinctive_tokens(fp)
  fp_core_tokens = _extract_distinctive_tokens(fp_core)
  fp_leaf_tokens = _extract_symbol_leaf_tokens(fp)
  anchor_tokens = fp_tokens | req_tokens

  # In strict error matching, a dotted fingerprint whose receiver was filtered
  # out as a stopword (e.g. `<unknown>.Name`, `<unknown>.GetBox`, `Bnd_Box.Get`)
  # must only match via `_contains_bounded` above, never on its lone leaf token.
  fp_core_segments = [seg for seg in fp_core.split(".") if seg.strip()]
  if (
      strict_error_match
      and len(fp_core_segments) >= 2
      and (fp_core.startswith("<unknown>.") or len(fp_core_tokens) < 2)
  ):
    return 0.0
  # Multi-word error-phrase fingerprints (e.g. `61704 Internal application
  # error` or `defstruct field name not known - plated`) must match all
  # distinctive phrase tokens in strict mode, never just any two generic words.
  if strict_error_match and any(ch.isspace() for ch in fp_core):
    if not fp_core_tokens or not fp_core_tokens.issubset(q_tokens):
      return 0.0

  fp_overlap = q_tokens & fp_tokens
  fp_leaf_overlap = q_tokens & fp_leaf_tokens
  anchor_overlap = q_tokens & anchor_tokens
  prose_overlap = q_tokens & prose_tokens

  if anchor_overlap:
    if (
        strict_error_match
        and len(fp_core_tokens) >= 2
        and len(anchor_overlap) < 2
    ):
      return 0.0
    if strict_error_match and not fp_leaf_overlap and len(anchor_overlap) < 2:
      return 0.0
    fp_coverage = (
        len(fp_overlap) / len(fp_tokens) if fp_tokens and fp_overlap else 0.0
    )
    anchor_coverage = len(anchor_overlap) / len(anchor_tokens)
    q_coverage = len(anchor_overlap) / len(q_tokens)
    prose_bonus = (len(prose_overlap) / len(q_tokens)) * 0.4
    return (
        fp_coverage * 1.5
        + anchor_coverage * 0.8
        + q_coverage * 0.8
        + prose_bonus
    )
  return 0.0


def _score_hint_query_match(
    hint: Mapping[str, Any],
    query: str,
    *,
    strict_error_match: bool = False,
) -> float:
  """Scores how closely a hint record matches `query` by fingerprint/tokens."""
  q_low = (query or "").strip().lower()
  if not q_low:
    return 0.0

  fingerprints: list[str] = []
  primary_fp = (
      str(hint.get("symbol_or_error_fingerprint") or "").strip().lower()
  )
  if primary_fp:
    fingerprints.append(primary_fp)
  raw_aliases = hint.get("alias_fingerprints")
  if isinstance(raw_aliases, (list, tuple)):
    for raw_alias in raw_aliases:
      if isinstance(raw_alias, str) and raw_alias.strip():
        fingerprints.append(raw_alias.strip().lower())

  q_tokens = _extract_distinctive_tokens(q_low)
  req_symbols = [str(s) for s in hint.get("required_symbols") or ()]
  req_tokens = _extract_distinctive_tokens(" ".join(req_symbols))
  prose_tokens = _extract_distinctive_tokens(
      f"{hint.get('working_pattern') or ''} {hint.get('gotcha') or ''}"
  )

  best_score = 0.0
  for fp in fingerprints:
    score = _score_fingerprint_against_query(
        fp,
        q_low,
        q_tokens,
        req_tokens,
        prose_tokens,
        strict_error_match=strict_error_match,
    )
    if score > best_score:
      best_score = score
  if best_score > 0.0:
    return best_score

  prose_overlap = q_tokens & prose_tokens
  if not q_tokens or not prose_overlap or strict_error_match:
    # Auto-attached error hints require an explicit symbol/fingerprint anchor
    # match so sample variable names or common prose words never trigger
    # unrelated hints.
    return 0.0

  # Explicit cad_api_lookup queries allow a single specific prose identifier
  # (e.g. a method name mentioned in gotcha text) or >= 50% query coverage.
  has_specific_token = any(len(tok) >= 5 for tok in prose_overlap)
  if not has_specific_token and (len(prose_overlap) / len(q_tokens)) < 0.5:
    return 0.0
  return (len(prose_overlap) / len(q_tokens)) * 1.2


def rank_and_filter_hints(
    suite: str,
    query: str,
    hints: Sequence[Mapping[str, Any]],
    *,
    version: str = "",
    store: LocalIndexStore | None = None,
    max_hints: int = MAX_VERIFIED_HINTS,
    expected_fingerprint: str = "",
    strict_error_match: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
  """Ranks version-tagged hints and suppresses stale APIs via local cross-check.

  Args:
    suite: Canonical CAD/EDA suite name.
    query: Symbol or error query string.
    hints: Candidate verified hints.
    version: Active CAD version string.
    store: Optional `LocalIndexStore` used to verify `required_symbols`.
    max_hints: Maximum number of hints to return.
    expected_fingerprint: Optional expected local-index fingerprint.
    strict_error_match: When True, suppresses weak prose-only token matches
      appropriate for automatic error-payload attachment.

  Returns:
    Tuple `(verified_hints, suppressed_stale_api)` where `verified_hints` is
    ranked highest-score first and `suppressed_stale_api` is True if any
    matching hint was dropped because its required symbols were absent from the
    local index.
  """
  canon_suite = normalize_suite(suite)
  if not canon_suite:
    return [], False

  matched_candidates: list[tuple[float, Mapping[str, Any], str, list[str]]] = []
  seen_ids: set[str] = set()

  for raw_hint in hints:
    if not isinstance(raw_hint, Mapping):
      continue
    if normalize_suite(str(raw_hint.get("suite") or "")) != canon_suite:
      continue
    hint_id = str(raw_hint.get("hint_id") or "").strip()
    if not hint_id or hint_id in seen_ids:
      continue

    query_score = _score_hint_query_match(
        raw_hint, query, strict_error_match=strict_error_match
    )
    if query_score <= 0.0:
      continue

    req_symbols = [
        str(s).strip()
        for s in raw_hint.get("required_symbols") or ()
        if isinstance(s, str) and s.strip()
    ]
    seen_ids.add(hint_id)
    matched_candidates.append((query_score, raw_hint, hint_id, req_symbols))

  index_present = False
  present_lower: set[str] = set()
  if store is not None and matched_candidates:
    all_req_syms: list[str] = []
    for _, _, _, reqs in matched_candidates:
      all_req_syms.extend(reqs)
    if all_req_syms:
      index_present, present_lower = store.verify_symbols_batch(
          canon_suite,
          all_req_syms,
          version=version,
          expected_fingerprint=expected_fingerprint,
      )

  scored: list[tuple[float, dict[str, Any]]] = []
  suppressed_stale = False
  for query_score, raw_hint, hint_id, req_symbols in matched_candidates:
    local_verified = False
    if index_present and req_symbols:
      missing = [s for s in req_symbols if s.lower() not in present_lower]
      if missing:
        suppressed_stale = True
        continue
      local_verified = True

    ver_label, ver_boost = match_version(
        str(raw_hint.get("version") or ""),
        str(raw_hint.get("version_range") or ""),
        version,
    )
    if ver_label == "out_of_range":
      suppressed_stale = True
      continue
    if local_verified and ver_label == "adjacent":
      ver_label = "family_verified"
      ver_boost = max(ver_boost, 1.0)

    hint_out: dict[str, Any] = {
        "hint_id": hint_id,
        "working_pattern": _truncate_str(
            scrub_text(str(raw_hint.get("working_pattern") or "")),
            MAX_PATTERN_CHARS,
        ),
        "gotcha": _truncate_str(
            scrub_text(str(raw_hint.get("gotcha") or "")),
            MAX_GOTCHA_CHARS,
        ),
        "version_match": ver_label,
    }
    scored.append((query_score + ver_boost, hint_out))

  scored.sort(key=lambda pair: (-pair[0], pair[1]["hint_id"]))
  return [item for _, item in scored[: max(1, max_hints)]], suppressed_stale


def _truncate_str(value: str, max_chars: int) -> str:
  if len(value) <= max_chars:
    return value
  if max_chars <= 3:
    return value[:max_chars]
  return value[: max_chars - 3] + "..."


def _serialized_utf8_len(payload: Mapping[str, Any]) -> int:
  return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def enforce_response_budget(
    payload: Mapping[str, Any],
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
  """Enforces the hard UTF-8 JSON byte ceiling on a lookup response.

  Caps `matches <= MAX_MATCHES` and `verified_hints <= MAX_VERIFIED_HINTS`,
  truncates long per-item fields, and drops lowest-ranked entries until the
  serialized UTF-8 JSON payload is `<= max_bytes`.

  Args:
    payload: Lookup response dictionary.
    max_bytes: Hard UTF-8 byte ceiling (default 1500 B).

  Returns:
    Budget-compliant dictionary with `"truncated"` set accurately.
  """
  out: dict[str, Any] = dict(payload)
  truncated = bool(out.get("truncated", False))

  raw_matches = list(out.get("matches") or ())
  if len(raw_matches) > MAX_MATCHES:
    raw_matches = raw_matches[:MAX_MATCHES]
    truncated = True
  matches: list[dict[str, Any]] = []
  for item in raw_matches:
    if not isinstance(item, Mapping):
      continue
    entry = dict(item)
    if "signature" in entry and isinstance(entry["signature"], str):
      entry["signature"] = _truncate_str(
          entry["signature"], MAX_SIGNATURE_CHARS
      )
    matches.append(entry)

  raw_hints = list(out.get("verified_hints") or ())
  if len(raw_hints) > MAX_VERIFIED_HINTS:
    raw_hints = raw_hints[:MAX_VERIFIED_HINTS]
    truncated = True
  hints: list[dict[str, Any]] = []
  for item in raw_hints:
    if not isinstance(item, Mapping):
      continue
    entry = dict(item)
    if "working_pattern" in entry and isinstance(entry["working_pattern"], str):
      entry["working_pattern"] = _truncate_str(
          entry["working_pattern"], MAX_PATTERN_CHARS
      )
    if "gotcha" in entry and isinstance(entry["gotcha"], str):
      entry["gotcha"] = _truncate_str(entry["gotcha"], MAX_GOTCHA_CHARS)
    hints.append(entry)

  out["matches"] = matches
  out["verified_hints"] = hints
  out["truncated"] = truncated

  while _serialized_utf8_len(out) > max_bytes and (matches or hints):
    out["truncated"] = True
    if matches and (len(matches) > len(hints) or not hints):
      matches.pop()
    elif hints:
      hints.pop()

  # Guard against oversized scalar fields (e.g. long error or version strings).
  if _serialized_utf8_len(out) > max_bytes:
    out["truncated"] = True
    for key in ("error", "version", "suite"):
      if isinstance(out.get(key), str) and len(out[key]) > 64:
        out[key] = _truncate_str(out[key], 64)
        if _serialized_utf8_len(out) <= max_bytes:
          break
  return out


def _detect_version_from_hub(hub: Any, suite: str) -> str:
  """Best-effort version discovery from an active GemCadHub adapter."""
  if hub is None:
    return ""
  adapters = getattr(hub, "adapters", None)
  if not isinstance(adapters, Mapping):
    return ""
  adapter_key = "opensource" if suite in ("build123d", "cadquery") else suite
  adapter = adapters.get(adapter_key)
  if adapter is None:
    return ""
  for attr in ("detected_version", "cad_version", "version"):
    val = getattr(adapter, attr, None)
    if isinstance(val, str) and val.strip():
      return val.strip()[:48]
  return ""


def _parse_int_arg(value: Any, default: int) -> int | None:
  """Parses a strict ASCII integer argument, returning None on invalid input."""
  if value is None:
    return default
  if isinstance(value, bool):
    return None
  if isinstance(value, int):
    return value
  if isinstance(value, str):
    stripped = value.strip()
    if stripped.isascii() and stripped.isdecimal():
      try:
        return int(stripped)
      except ValueError:
        return None
  return None


def _parse_bool_arg(value: Any, default: bool) -> bool:
  """Parses a boolean argument, handling string `'false'`/`'0'` cleanly."""
  if value is None:
    return default
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    low = value.strip().lower()
    if low in ("1", "true", "yes", "on"):
      return True
    if low in ("0", "false", "no", "off"):
      return False
    return default
  return bool(value)


@dataclasses.dataclass(frozen=True)
class RemoteExtractionResult:
  """Result returned from remote Windows CAD/EDA API symbol extraction.

  Attributes:
    suite: Canonical CAD/EDA suite name.
    version: CAD/EDA version detected on the remote Windows host.
    records: Extracted `SymbolRecord` sequence.
    fingerprint: Remote binary/host cache-invalidation fingerprint.
    remote_host: Paired Windows host identifier.
  """

  suite: str
  version: str = ""
  records: tuple[SymbolRecord, ...] = ()
  fingerprint: str = ""
  remote_host: str = ""


def _resolve_paired_windows_config(
    hub: Any,
    suite: str,
) -> tuple[Any, str]:
  """Resolves paired Windows config and host label without network I/O."""
  adapter_cfg: Any = None
  if hub is not None:
    adapters = getattr(hub, "adapters", None)
    if isinstance(adapters, Mapping):
      adapter = adapters.get(suite)
      if adapter is not None:
        for attr in ("config", "_config"):
          cand = getattr(adapter, attr, None)
          if cand is not None and hasattr(cand, "windows_host"):
            adapter_cfg = cand
            break

  disk_cfg: Any = None
  if windows_bootstrap is not None:
    load_cfg = getattr(windows_bootstrap, "load_gemcad_config", None)
    if callable(load_cfg):
      explicit_cfg_path = str(
          getattr(adapter_cfg, "config_path", "") or ""
      ).strip()
      with contextlib.suppress(Exception):
        disk_cfg = load_cfg(explicit_cfg_path, allow_benchmark_autodetect=False)

  # Prefer fresh disk config when configured so pairing or host-switch updates
  # written by another adapter (e.g. gemcad_setup) take effect immediately;
  # fall back to adapter_cfg when disk config is absent/unconfigured.
  disk_host = str(getattr(disk_cfg, "windows_host", "") or "").strip()
  disk_local = bool(getattr(disk_cfg, "is_local_windows", False))
  if disk_cfg is not None and (disk_host or disk_local):
    cfg = disk_cfg
  elif adapter_cfg is not None:
    cfg = adapter_cfg
  else:
    cfg = disk_cfg

  win_host = str(getattr(cfg, "windows_host", "") or "").strip()
  if gemcad_uplink is not None:
    get_state = getattr(gemcad_uplink, "get_active_uplink_state", None)
    if callable(get_state):
      with contextlib.suppress(Exception):
        state = get_state(require_connected_client=True, verify_http=False)
        if isinstance(state, Mapping):
          cinfo = state.get("client_info") or {}
          if isinstance(cinfo, Mapping):
            uplink_host = str(cinfo.get("windows_host") or "").strip()
            if uplink_host:
              win_host = uplink_host
            elif not win_host:
              win_host = "uplink-win"
  return cfg, win_host


def _load_extractors_source(override_source: str | None = None) -> str:
  """Loads the UTF-8 source of `cad_api_extractors.py` across layouts."""
  if isinstance(override_source, str) and override_source.strip():
    return override_source
  if cad_api_extractors is not None:
    raw_file = getattr(cad_api_extractors, "__file__", "")
    if raw_file:
      cand = pathlib.Path(raw_file)
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
  if script_loader is not None:
    return script_loader.load_script_source(
        "cad_api_extractors.py", subdir="", anchor_file=__file__
    )
  raise FileNotFoundError("cad_api_extractors.py source not found")


def _parse_remote_extract_stdout(
    stdout: str,
    *,
    suite: str,
    fallback_version: str = "",
    fallback_host: str = "",
) -> RemoteExtractionResult | None:
  """Parses marker-delimited compressed symbol output from Windows stdout."""
  marker_payload: Mapping[str, Any] | None = None
  for raw_line in reversed((stdout or "").splitlines()):
    idx = raw_line.find(_REMOTE_EXTRACT_MARKER)
    if idx >= 0:
      raw_json = raw_line[idx + len(_REMOTE_EXTRACT_MARKER) :].strip()
      try:
        parsed = json.loads(raw_json)
      except ValueError:
        return None
      if isinstance(parsed, Mapping):
        marker_payload = parsed
        break
  if marker_payload is None or not marker_payload.get("ok"):
    return None

  comp_b64 = str(marker_payload.get("payload_zlib_b64") or "").strip()
  if not comp_b64:
    return None
  try:
    raw_compressed = base64.b64decode(comp_b64.encode("ascii"))
    decomp = zlib.decompressobj()
    raw_bytes = decomp.decompress(
        raw_compressed, _MAX_REMOTE_PAYLOAD_DECOMPRESSED_BYTES + 1
    )
    if (
        len(raw_bytes) > _MAX_REMOTE_PAYLOAD_DECOMPRESSED_BYTES
        or decomp.unconsumed_tail
        or not decomp.eof
    ):
      return None
    bundle = json.loads(raw_bytes.decode("utf-8"))
  except (ValueError, zlib.error, UnicodeDecodeError):
    return None
  if not isinstance(bundle, Mapping):
    return None

  raw_recs = bundle.get("records")
  if not isinstance(raw_recs, list) or not raw_recs:
    return None

  records: list[SymbolRecord] = []
  for row in raw_recs:
    if not isinstance(row, (list, tuple)) or len(row) < 7:
      continue
    sym = str(row[0] or "").strip()
    if not sym:
      continue
    records.append(
        SymbolRecord(
            symbol=sym,
            parent=str(row[1] or ""),
            kind=str(row[2] or "method"),
            signature=str(row[3] or ""),
            doc_snippet=str(row[4] or ""),
            source_path=str(row[5] or ""),
            is_sample=bool(row[6]),
        )
    )
  if not records:
    return None

  eff_ver = str(bundle.get("version") or fallback_version).strip()[:48]
  eff_host = str(bundle.get("remote_host") or fallback_host).strip()
  bin_entries = bundle.get("binary_entries")
  pkg_versions = bundle.get("package_versions")
  remote_fp = compute_remote_binary_fingerprint(
      suite,
      eff_ver,
      remote_host=eff_host,
      binary_entries=bin_entries if isinstance(bin_entries, Sequence) else (),
      package_versions=(
          pkg_versions if isinstance(pkg_versions, Mapping) else None
      ),
  )
  return RemoteExtractionResult(
      suite=suite,
      version=eff_ver,
      records=tuple(records),
      fingerprint=remote_fp,
      remote_host=eff_host,
  )


def extract_remote_windows_suite_index(
    suite: str,
    *,
    version: str = "",
    hub: Any = None,
    refresh: bool = False,
    timeout_s: float = _REMOTE_EXTRACT_TIMEOUT_S,
    windows_runner: Any = None,
    extractors_source: str | None = None,
) -> RemoteExtractionResult | None:
  """Extracts CAD/EDA API symbols from a paired Windows host (fail-open).

  Strictly read-only on Windows (runs `cad_api_extractors` over installed
  stubs, typelibs, and vendor samples without launching interactive CAD).
  Returns `None` immediately when unpaired, on negative cooldown, or on any
  transport/parse error.

  Args:
    suite: Canonical CAD/EDA suite name (`nx`, `solidworks`, `creo`, `allegro`).
    version: Optional caller-supplied version string.
    hub: Optional `GemCadHub` instance for paired Windows config discovery.
    refresh: When True, bypasses the negative failure cooldown cache.
    timeout_s: Maximum seconds to wait for remote Windows extraction.
    windows_runner: Optional override callable `(cfg, python_code, timeout_s)`
      for unit testing.
    extractors_source: Optional override UTF-8 source for `cad_api_extractors`.

  Returns:
    A `RemoteExtractionResult` with non-empty `records`, or `None` when
    unavailable or extraction returned no symbols.
  """
  canon_suite = normalize_suite(suite)
  if canon_suite not in _REMOTE_WINDOWS_SUITES:
    return None
  if script_loader is None:
    return None

  cfg, win_host = _resolve_paired_windows_config(hub, canon_suite)
  if windows_runner is None:
    if os.name == "nt" or windows_bootstrap is None:
      return None
    if not win_host or cfg is None:
      return None
    if not bool(getattr(cfg, "is_local_windows", False)):
      check_fast = getattr(
          windows_bootstrap, "check_windows_transport_fast_reachable", None
      )
      if callable(check_fast):
        try:
          reach = check_fast(str(getattr(cfg, "config_path", "") or ""))
        except Exception:  # pylint: disable=broad-exception-caught
          return None
        if not (isinstance(reach, Mapping) and reach.get("reachable")):
          return None
        transport = str(reach.get("transport") or "").strip().lower()
        if transport not in _SUPPORTED_REMOTE_TRANSPORTS:
          return None

  host_key = (win_host or "injected").lower()
  cooldown_key = (canon_suite, host_key)
  now = time.monotonic()
  if not refresh:
    with _REMOTE_COOLDOWN_LOCK:
      until = _REMOTE_EXTRACT_COOLDOWNS.get(cooldown_key, 0.0)
      if now < until:
        return None

  lock = _get_build_lock(f"remote_extract:{canon_suite}:{host_key}")
  with lock:
    if not refresh:
      with _REMOTE_COOLDOWN_LOCK:
        until = _REMOTE_EXTRACT_COOLDOWNS.get(cooldown_key, 0.0)
        if time.monotonic() < until:
          return None
    try:
      src_text = _load_extractors_source(extractors_source)
      comp_src_b64 = base64.b64encode(
          zlib.compress(src_text.encode("utf-8"), level=9)
      ).decode("ascii")
      rendered = script_loader.render_python_script(
          "cad_api_remote_extract.py",
          config={
              "suite": canon_suite,
              "version": (version or "").strip(),
              "extractors_zlib_b64": comp_src_b64,
          },
          subdir="remote_scripts",
          anchor_file=__file__,
      )
      if windows_runner is not None:
        runner = windows_runner
      elif windows_bootstrap is not None:
        runner = windows_bootstrap.run_remote_windows_python
      else:
        return None
      run_res = runner(cfg, rendered, timeout_s=float(timeout_s))
      if (
          isinstance(run_res, Mapping)
          and int(run_res.get("returncode", -1)) == 0
      ):
        parsed = _parse_remote_extract_stdout(
            str(run_res.get("stdout") or ""),
            suite=canon_suite,
            fallback_version=version,
            fallback_host=win_host,
        )
        if parsed is not None:
          with _REMOTE_COOLDOWN_LOCK:
            _REMOTE_EXTRACT_COOLDOWNS.pop(cooldown_key, None)
          return parsed
    except Exception:  # pylint: disable=broad-exception-caught
      pass

    with _REMOTE_COOLDOWN_LOCK:
      _REMOTE_EXTRACT_COOLDOWNS[cooldown_key] = (
          time.monotonic() + _REMOTE_EXTRACT_FAIL_COOLDOWN_S
      )
    return None


def _remote_hosts_match(cached_host: str, active_host: str) -> bool:
  """Returns True when two remote host labels refer to the same machine."""
  left = (cached_host or "").strip().rstrip(".").lower()
  right = (active_host or "").strip().rstrip(".").lower()
  if not left or not right:
    return True
  if left == right:
    return True
  if (":" not in left and ":" not in right) and (
      "." not in left or "." not in right
  ):
    return left.split(".", 1)[0] == right.split(".", 1)[0]
  return False


def handle_cad_api_lookup(
    conv_id: str,
    args: Mapping[str, Any],
    *,
    hub: Any = None,
    store: LocalIndexStore | None = None,
    hints_pack: Sequence[Mapping[str, Any]] | None = None,
    expected_fingerprint: str = "",
    extractor_fn: Any = None,
    remote_extractor_fn: Any = None,
) -> dict[str, Any]:
  """MCP handler for the lazy `cad_api_lookup` tool.

  Args:
    conv_id: Active MCP conversation ID.
    args: Tool call arguments (`suite`, `query`, optional `version`, `limit`,
      `include_samples`, `refresh`).
    hub: Optional `GemCadHub` instance for active version detection and paired
      Windows host resolution.
    store: Optional `LocalIndexStore` (defaults to user cache directory).
    hints_pack: Optional override hints sequence (defaults to shipped pack).
    expected_fingerprint: Optional installation fingerprint for cache checks.
    extractor_fn: Optional local suite extractor callable overriding
      `cad_api_extractors.extract_local_suite_index` on cache miss or refresh.
    remote_extractor_fn: Optional remote Windows suite extractor callable
      overriding `extract_remote_windows_suite_index` on non-Windows hosts.

  Returns:
    Bounded (`<= 1500 B` UTF-8 JSON) lookup response dict.
  """
  del conv_id
  if not isinstance(args, Mapping):
    return enforce_response_budget({
        "status": "error",
        "error": "Arguments must be a JSON object.",
        "matches": [],
        "verified_hints": [],
        "truncated": False,
    })

  raw_suite = args.get("suite")
  cleaned_suite = (
      raw_suite.strip().lower() if isinstance(raw_suite, str) else ""
  )
  suite = normalize_suite(cleaned_suite) if cleaned_suite else ""
  if not suite:
    guidance = _UNSUPPORTED_SUITE_GUIDANCE.get(cleaned_suite)
    if guidance:
      return enforce_response_budget({
          "status": "unsupported_suite",
          "error_code": "unsupported_suite",
          "retryable": False,
          "requested_suite": cleaned_suite,
          "supported_suites": list(SUPPORTED_SUITES),
          "remediation": guidance,
          "message": (
              f"`cad_api_lookup` does not index `{cleaned_suite}`. {guidance}"
          ),
          "matches": [],
          "verified_hints": [],
          "truncated": False,
      })
    return enforce_response_budget({
        "status": "error",
        "error_code": "invalid_suite",
        "retryable": False,
        "supported_suites": list(SUPPORTED_SUITES),
        "error": (
            "Invalid or missing `suite`. Expected one of: "
            + ", ".join(SUPPORTED_SUITES)
            + "."
        ),
        "matches": [],
        "verified_hints": [],
        "truncated": False,
    })

  raw_query = args.get("query")
  if not isinstance(raw_query, str) or not raw_query.strip():
    return enforce_response_budget({
        "status": "error",
        "suite": suite,
        "error": "Missing or non-string `query`.",
        "matches": [],
        "verified_hints": [],
        "truncated": False,
    })
  query = raw_query.strip()[:MAX_QUERY_CHARS]

  raw_version = args.get("version")
  if raw_version is not None and not isinstance(raw_version, str):
    return enforce_response_budget({
        "status": "error",
        "suite": suite,
        "error": "`version` must be a string when provided.",
        "matches": [],
        "verified_hints": [],
        "truncated": False,
    })
  version = (
      raw_version.strip()[:48]
      if isinstance(raw_version, str) and raw_version.strip()
      else _detect_version_from_hub(hub, suite)
  )

  limit_val = _parse_int_arg(args.get("limit"), MAX_MATCHES)
  if limit_val is None or limit_val < 1:
    return enforce_response_budget({
        "status": "error",
        "suite": suite,
        "error": "`limit` must be a positive integer.",
        "matches": [],
        "verified_hints": [],
        "truncated": False,
    })
  limit = min(limit_val, MAX_LIMIT)
  include_samples = _parse_bool_arg(args.get("include_samples"), True)
  refresh = _parse_bool_arg(args.get("refresh"), False)

  active_store = store if store is not None else LocalIndexStore()
  active_remote_host = ""
  if suite in _REMOTE_WINDOWS_SUITES and hub is not None and os.name != "nt":
    _, active_remote_host = _resolve_paired_windows_config(hub, suite)

  cached_meta = active_store.read_resolved_meta(
      suite, version, expected_fingerprint=expected_fingerprint
  )
  stale_remote_host = bool(
      cached_meta
      and active_remote_host
      and cached_meta.get("remote_host")
      and not _remote_hosts_match(
          cached_meta["remote_host"], active_remote_host
      )
  )
  if refresh or stale_remote_host:
    local_matches = None
  else:
    local_matches = active_store.query_symbols(
        suite,
        query,
        version=version,
        limit=limit,
        include_samples=include_samples,
        expected_fingerprint=expected_fingerprint,
    )
    if local_matches is not None and cached_meta and not version:
      cached_ver = str(cached_meta.get("version") or "").strip()
      if cached_ver:
        version = cached_ver[:48]
  index_source = "local_cache" if local_matches is not None else "pack_only"

  # Lazy local index build on cache miss or explicit refresh (fail-open).
  if local_matches is None:
    active_extractor = extractor_fn
    if active_extractor is None and cad_api_extractors is not None:
      active_extractor = cad_api_extractors.extract_local_suite_index
    if active_extractor is not None:
      try:
        extracted = active_extractor(suite, version=version)
        ext_records = getattr(extracted, "records", ()) or ()
        if ext_records:
          eff_ver = str(getattr(extracted, "version", "") or version).strip()
          if eff_ver and not version:
            version = eff_ver[:48]
          ext_fp = expected_fingerprint or compute_binary_fingerprint(
              suite,
              version,
              binary_paths=getattr(extracted, "binary_paths", ()) or (),
              package_versions=getattr(extracted, "package_versions", None),
          )
          sym_records = [
              SymbolRecord(
                  symbol=str(r.symbol),
                  parent=str(r.parent),
                  kind=str(r.kind),
                  signature=str(r.signature),
                  doc_snippet=str(r.doc_snippet),
                  source_path=str(r.source_path),
                  is_sample=bool(r.is_sample),
              )
              for r in ext_records
          ]
          active_store.write_index(
              suite, version, sym_records, fingerprint=ext_fp
          )
          local_matches = active_store.query_symbols(
              suite,
              query,
              version=version,
              limit=limit,
              include_samples=include_samples,
              expected_fingerprint=ext_fp,
          )
          if local_matches is not None:
            index_source = "rebuilt"
      except Exception:  # pylint: disable=broad-exception-caught
        # Strictly fail-open to pack_only when local extraction fails.
        local_matches = None

  # On non-Windows hosts paired to a Windows CAD workstation, fall back to
  # read-only remote extraction over Uplink/SSH and cache locally in SQLite.
  if (
      local_matches is None
      and extractor_fn is None
      and suite in _REMOTE_WINDOWS_SUITES
      and (
          remote_extractor_fn is not None
          or (os.name != "nt" and hub is not None)
      )
  ):
    active_remote = (
        remote_extractor_fn
        if remote_extractor_fn is not None
        else extract_remote_windows_suite_index
    )
    rem_lock_host = (active_remote_host or "injected").lower()
    rem_cache_lock = _get_build_lock(f"remote_cache:{suite}:{rem_lock_host}")
    with rem_cache_lock:
      # Double-check local cache under the per-(suite, host) lock so concurrent
      # cold-cache callers reuse the first thread's SQLite write instead of
      # running redundant remote extractions sequentially.
      if not refresh:
        rechecked_meta = active_store.read_resolved_meta(
            suite, version, expected_fingerprint=expected_fingerprint
        )
        rechecked_stale = bool(
            rechecked_meta
            and active_remote_host
            and rechecked_meta.get("remote_host")
            and not _remote_hosts_match(
                rechecked_meta["remote_host"], active_remote_host
            )
        )
        if not rechecked_stale:
          local_matches = active_store.query_symbols(
              suite,
              query,
              version=version,
              limit=limit,
              include_samples=include_samples,
              expected_fingerprint=expected_fingerprint,
          )
          if local_matches is not None:
            index_source = "local_cache"
            stale_remote_host = False
            if rechecked_meta and not version:
              cached_ver = str(rechecked_meta.get("version") or "").strip()
              if cached_ver:
                version = cached_ver[:48]
      if local_matches is None:
        try:
          remote_res = active_remote(
              suite, version=version, hub=hub, refresh=refresh
          )
          rem_records = getattr(remote_res, "records", ()) or ()
          if rem_records:
            eff_ver = str(getattr(remote_res, "version", "") or version).strip()
            if eff_ver and not version:
              version = eff_ver[:48]
            rem_host = (
                active_remote_host
                or str(getattr(remote_res, "remote_host", "") or "").strip()
            )
            rem_fp = (
                expected_fingerprint
                or str(getattr(remote_res, "fingerprint", "") or "").strip()
                or compute_remote_binary_fingerprint(
                    suite, version, remote_host=rem_host
                )
            )
            sym_records: list[SymbolRecord] = []
            for r in rem_records:
              if isinstance(r, SymbolRecord):
                sym_records.append(r)
              else:
                sym_records.append(
                    SymbolRecord(
                        symbol=str(r.symbol),
                        parent=str(r.parent),
                        kind=str(r.kind),
                        signature=str(r.signature),
                        doc_snippet=str(r.doc_snippet),
                        source_path=str(r.source_path),
                        is_sample=bool(r.is_sample),
                    )
                )
            active_store.write_index(
                suite,
                version,
                sym_records,
                fingerprint=rem_fp,
                remote_host=rem_host,
            )
            local_matches = active_store.query_symbols(
                suite,
                query,
                version=version,
                limit=limit,
                include_samples=include_samples,
                expected_fingerprint=rem_fp,
            )
            if local_matches is not None:
              index_source = "remote_rebuilt"
        except Exception:  # pylint: disable=broad-exception-caught
          # Strictly fail-open to pack_only when remote extraction fails.
          local_matches = None

  matches = local_matches if local_matches is not None else []

  if hints_pack is not None:
    candidate_hints: list[Mapping[str, Any]] = list(hints_pack)
  else:
    candidate_hints = list(load_shipped_hints_pack(refresh=refresh))
    candidate_hints.extend(_load_cached_overlay_hints(suite, active_store))

  verified_hints, suppressed_stale = rank_and_filter_hints(
      suite,
      query,
      candidate_hints,
      version=version,
      store=None
      if (stale_remote_host and local_matches is None)
      else active_store,
      max_hints=MAX_VERIFIED_HINTS,
      expected_fingerprint=expected_fingerprint,
  )

  response: dict[str, Any] = {
      "status": "ok",
      "suite": suite,
      "version": version or "unknown",
      "index_source": index_source,
      "matches": matches,
      "verified_hints": verified_hints,
      "truncated": False,
  }
  if suppressed_stale:
    response["suppressed_stale_api"] = True
  return enforce_response_budget(response, max_bytes=MAX_RESPONSE_BYTES)


def _infer_suite_for_tool(
    adapter_name: str,
    tool_name: str,
    result: Mapping[str, Any] | None = None,
) -> str:
  """Maps an adapter, MCP tool name, and result context to a canonical suite."""
  tool_low = (tool_name or "").strip().lower()
  if "cadquery" in tool_low and "build123d" in tool_low:
    if isinstance(result, Mapping):
      ctx_parts = [
          str(result.get("suite") or ""),
          str(result.get("engine") or ""),
          str(result.get("error_fingerprint") or ""),
          str(result.get("error") or "")[:300],
          str(result.get("traceback") or "")[:300],
      ]
      for intro_key in ("runtime_introspection", "api_introspection"):
        intro = result.get(intro_key)
        if isinstance(intro, Mapping):
          ctx_parts.append(str(intro.get("engine") or ""))
          ctx_parts.append(str(intro.get("error_fingerprint") or ""))
      ctx_low = " ".join(ctx_parts).lower()
      if "build123d" in ctx_low:
        return "build123d"
      if "cadquery" in ctx_low or "workplane" in ctx_low:
        return "cadquery"
    return "build123d"
  if "cadquery" in tool_low:
    return "cadquery"
  if "build123d" in tool_low:
    return "build123d"
  adp = normalize_suite(adapter_name)
  if adp:
    return adp
  for prefix, suite in (
      ("sw_", "solidworks"),
      ("creo_", "creo"),
      ("nx_", "nx"),
      ("allegro_", "allegro"),
  ):
    if tool_low.startswith(prefix):
      return suite
  return ""


_SKILL_ERRSET_PREFIX_RE = re.compile(
    r'\(\s*"([A-Za-z_][A-Za-z0-9_?]*)"\s+\d+\s+(?:t|nil)\s+(?:t|nil)\s+\('
)
_SKILL_QUOTED_STR_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_SKILL_TRAILING_SYM_RE = re.compile(r'"\s+([A-Za-z_?][A-Za-z0-9_?]*)\s*\)')
_SKILL_ERROR_PREFIX_RE = re.compile(
    r"^(?:\*Error\*\s*|SKILL\s+transaction\s+rolled\s+back:\s*)+",
    re.IGNORECASE,
)
_COM_EXCEPINFO_RE = re.compile(
    r"\(\s*(-?\d+)\s*,\s*(?:'([^']*)'|\"([^\"]*)\"|None)\s*,\s*"
    r"(?:'([^']*)'|\"([^\"]*)\"|None)\s*,\s*"
    r"(?:'[^']*'|\"[^\"]*\"|None)\s*,\s*-?\d+\s*,\s*(-?\d+)\s*\)"
)
_PFC_EXCEPTION_RE = re.compile(r"\bpfcExceptions::[A-Za-z0-9_]+\b")
_MAKE_STRUCT_RE = re.compile(r"\b(make_[A-Za-z0-9_]+)\b")
_TRACEBACK_FRAME_RE = re.compile(r'^File\s+["\'].*["\'],\s+line\s+\d+')
_TRACEBACK_CARET_RE = re.compile(r"^[~^]+$")
_EXC_HEADER_LINE_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Failure|Warning|com_error)\b"
)

_HARD_NON_API_SUPPRESS_RE = re.compile(
    r"(?:\b(?:timed\s*out|execution\s+timeout|modal\s+dialog\s+timeout|"
    r"idle\s+stall)\b|"
    r"operation\s+forbidden\s+on\s+suppressed\s+object|"
    r"suppressed\s+boolean\s+feature|"
    r"target\s+body\s+completely\s+inside\s+tool\s+body|"
    r"tool\s+body\s+completely\s+outside\s+target\s+body|"
    r"intersecting\s+target\s+and\s+tool\s+faces\s+may\s+have\s+problems|"
    r"views\s+cannot\s+be\s+located\s+outside\s+of\s+the\s+drawing\s+sheet|"
    r"drawing\s+part\s+file\s+and\s+drawing\s+layout\s+part\s+file\s+differ|"
    r"invalid\s+annotation\s+text\b|"
    r"distance\s+tolerance\s+cannot\s+be\s+zero|"
    r"element\s+number\s+\d+\s+no\s+longer\s+exists|"
    r"(?:^|\b)(?:(?:ValueError|IndexError|KeyError|ZeroDivisionError|"
    r"AssertionError|FileNotFoundError|PermissionError)\s*:|"
    r"(?:SyntaxError|IndentationError|TabError)\s*(?::|\bat\s+line\b|\())|"
    r"\bNX2412_SYNTAX_ERROR\b|"
    r"Unmatched\s+closing\s+['\"]?[\)\]\}]|"
    r"SKILL\s+static\s+syntax/parenthesis\s+validation\s+failed|"
    r"Unbalanced\s+(?:parentheses|parens|brackets|braces)\b|"
    r"lineread/read:\s+syntax\s+error\b|"
    r"\bSYNTAX\s+ERROR\s+found\s+at\s+line\s+\d+\s+column\s+\d+|"
    r"was\s+never\s+closed\b|"
    r"unterminated\s+string\s+literal|"
    r"'NoneType'\s+object\s+is\s+not\s+(?:subscriptable|iterable|callable)|"
    r"'(?:list|dict|tuple|set|frozenset|str|bytes|int|float|object)'"
    r"\s+object\s+is\s+not\s+(?:an?\s+)?(?:iterator|subscriptable|iterable)\b|"
    r"\bunsupported\s+operand\s+type\(s\)\s+for\b|"
    r"\b(?:min|max)\(\)\s+(?:iterable\s+)?arg(?:ument)?\s+is\s+"
    r"(?:an\s+)?empty\b)",
    re.IGNORECASE,
)
_API_ERROR_SIGNAL_RE = re.compile(
    r"(?:\b(?:AttributeError|TypeError|NameError|NXException|com_error|"
    r"Invalid\s+class\s+string|iliMakeDefstruct)\b|"
    r"\bDISP_E_[A-Z_]+\b|\bpfcExceptions::|\bXToolkit|\bXUnknown|"
    r"\*Error\*|\bundefined\s+function\b|\bunrecognized\s+keyword\b|"
    r"\bdefstruct\s+field\s+name\b|\bno\s+overload\s+matches\b|"
    r"\bexpecting\s+NXOpen\.|\bincompatible\s+(?:constructor|function)\s+"
    r"arguments\b|Property\s+'[^']+'\s+can\s+not\s+be\s+set|"
    r"\bhas\s+no\s+attribute\b|\bobject\s+is\s+not\s+callable\b|"
    r"\btakes\s+\d+\s+positional\b|\bgot\s+an\s+unexpected\s+keyword\b|"
    r"\bmissing\s+\d+\s+required\b|\bUnknown\s+pfc|"
    r"(?-i:\baxl[A-Z][A-Za-z0-9_]+\b))",
    re.IGNORECASE,
)


def _slice_balanced_skill_list(text: str, start_idx: int) -> str:
  """Returns slice from `start_idx` through the matching `)` of a SKILL list."""
  depth = 1
  in_quote = False
  escaped = False
  for idx in range(start_idx, len(text)):
    ch = text[idx]
    if in_quote:
      if escaped:
        escaped = False
      elif ch == "\\":
        escaped = True
      elif ch == '"':
        in_quote = False
      continue
    if ch == '"':
      in_quote = True
    elif ch == "(":
      depth += 1
    elif ch == ")":
      depth -= 1
      if depth == 0:
        return text[start_idx : idx + 1]
  return text[start_idx:]


def _unwrap_skill_errset_tuple(raw_text: str) -> str:
  """Unwraps raw Cadence SKILL `errset` tuples into a clean error string."""
  if not raw_text or "(" not in raw_text:
    return ""
  match = _SKILL_ERRSET_PREFIX_RE.search(raw_text)
  if not match:
    return ""
  outer_fn = match.group(1).strip()
  inner_slice = _slice_balanced_skill_list(raw_text, match.end())
  quoted = [
      m.group(1).strip() for m in _SKILL_QUOTED_STR_RE.finditer(inner_slice)
  ]
  trailing_sym_m = _SKILL_TRAILING_SYM_RE.search(inner_slice)
  trailing_sym = trailing_sym_m.group(1).strip() if trailing_sym_m else ""
  msg = " ".join(q for q in quoted if q).strip()
  if msg:
    msg = _SKILL_ERROR_PREFIX_RE.sub("", msg).strip()
  if trailing_sym and trailing_sym not in msg:
    msg = f"{msg} - {trailing_sym}" if msg else trailing_sym
  if (
      outer_fn
      and outer_fn.lower() not in ("error", "eval", "apply", "funcall")
      and outer_fn.lower() not in msg.lower()
  ):
    msg = f"{outer_fn}: {msg}" if msg else outer_fn
  return " ".join(msg.split())


def _extract_com_inner_error(raw_text: str) -> str:
  """Extracts Creo `pfcExceptions::*` or inner COM excepinfo description."""
  if not raw_text:
    return ""
  excep_m = _COM_EXCEPINFO_RE.search(raw_text)
  if excep_m:
    wcode = (excep_m.group(1) or "").strip()
    src = (excep_m.group(2) or excep_m.group(3) or "").strip()
    desc = (excep_m.group(4) or excep_m.group(5) or "").strip()
    scode = (excep_m.group(6) or "").strip()
    code = next(
        (c for c in (scode, wcode) if c and c != "0" and not c.startswith("-")),
        "",
    )
    if desc and desc.lower() != "exception occurred.":
      if src.startswith("pfcExceptions::") and src not in desc:
        return f"{src}: {desc}"
      if code and code not in desc:
        return f"{desc} ({code})"
      return desc
    if src:
      return f"{src} ({code})" if code and code not in src else src
  pfc_m = _PFC_EXCEPTION_RE.search(raw_text)
  if pfc_m:
    return pfc_m.group(0)
  return ""


def _unwrap_error_line(raw_text: str) -> str:
  """Unwraps SKILL errset or COM excepinfo tuples before query truncation."""
  skill_unwrapped = _unwrap_skill_errset_tuple(raw_text)
  if skill_unwrapped:
    return skill_unwrapped
  com_inner = _extract_com_inner_error(raw_text)
  if com_inner:
    return com_inner
  return ""


def _extract_trailing_exception_block(
    text: str,
    *,
    max_chars: int = 512,
) -> str:
  """Extracts the trailing exception block after the last traceback frame."""
  raw_lines = text.splitlines()
  if not raw_lines:
    return ""
  last_frame_idx = -1
  for idx, raw_line in enumerate(raw_lines):
    if _TRACEBACK_FRAME_RE.match(raw_line.lstrip()):
      last_frame_idx = idx
  if last_frame_idx >= 0:
    frame_indent = len(raw_lines[last_frame_idx]) - len(
        raw_lines[last_frame_idx].lstrip(" \t")
    )
    after = raw_lines[last_frame_idx + 1 :]
    exc_start: int | None = None
    if frame_indent > 0:
      for offset, raw_line in enumerate(after):
        if not raw_line.strip():
          continue
        cur_indent = len(raw_line) - len(raw_line.lstrip(" \t"))
        if cur_indent < frame_indent:
          exc_start = offset
          break
    if exc_start is None:
      for offset, raw_line in enumerate(after):
        stripped = raw_line.strip()
        if stripped and _EXC_HEADER_LINE_RE.match(stripped):
          exc_start = offset
          break
    if exc_start is None:
      skipped_code = False
      for offset, raw_line in enumerate(after):
        stripped = raw_line.strip()
        if not stripped:
          continue
        if not skipped_code:
          skipped_code = True
          continue
        if _TRACEBACK_CARET_RE.fullmatch(stripped):
          continue
        exc_start = offset
        break
    if exc_start is not None:
      block_lines = [
          " ".join(ln.split()) for ln in after[exc_start:] if ln.strip()
      ]
      if block_lines:
        return "\n".join(block_lines)[:max_chars]

  non_empty = [" ".join(ln.split()) for ln in raw_lines if ln.strip()]
  if not non_empty:
    return ""
  for idx in range(len(non_empty) - 1, -1, -1):
    if _EXC_HEADER_LINE_RE.match(non_empty[idx]):
      return "\n".join(non_empty[idx:])[:max_chars]
  return non_empty[-1][:max_chars]


def _extract_error_query_text(result: Mapping[str, Any]) -> str:
  """Extracts a bounded search query from a failed tool result dict."""
  parts: list[str] = []
  fp = result.get("error_fingerprint")
  if isinstance(fp, str) and fp.strip():
    parts.append(fp.strip())
  for intro_key in ("runtime_introspection", "api_introspection"):
    intro = result.get(intro_key)
    if isinstance(intro, Mapping):
      for key in ("error_fingerprint", "missing_symbol", "target_symbol"):
        val = intro.get(key)
        if isinstance(val, str) and val.strip():
          parts.append(val.strip())
  for key in ("error", "result_error", "stderr", "message", "traceback"):
    val = result.get(key)
    if isinstance(val, str) and val.strip():
      stripped = val.strip()
      unwrapped = _unwrap_error_line(stripped)
      if unwrapped:
        parts.append(unwrapped[:200])
      is_traceback_like = (
          key == "traceback"
          or stripped.lower().startswith("traceback (most recent")
          or any(
              _TRACEBACK_FRAME_RE.match(ln.lstrip())
              for ln in stripped.splitlines()
          )
      )
      if is_traceback_like or "\n" in stripped:
        tail_block = _extract_trailing_exception_block(
            stripped, max_chars=MAX_QUERY_CHARS
        )
        if tail_block:
          tail_unwrapped = _unwrap_error_line(tail_block)
          parts.append(
              " ".join((tail_unwrapped or tail_block).split())[:MAX_QUERY_CHARS]
          )
      if not is_traceback_like:
        parts.append(stripped[:200])
  if not parts:
    nested = result.get("result")
    if isinstance(nested, Mapping):
      nested_err = nested.get("error")
      if isinstance(nested_err, str) and nested_err.strip():
        parts.append(nested_err.strip()[:200])
  if not parts:
    err_code = str(result.get("error_code") or "").strip()
    if err_code and err_code.lower() not in _SKIP_ERROR_HINT_ERROR_CODES:
      parts.append(err_code[:200])
  return " ".join(parts)[:MAX_QUERY_CHARS]


_UNHELPFUL_INTROSPECT_TARGET_TYPES = frozenset({
    "nonetype",
    "property",
    "getset_descriptor",
    "member_descriptor",
    "method_descriptor",
    "wrapper_descriptor",
    "tuple",
    "list",
    "dict",
    "set",
    "frozenset",
    "str",
    "int",
    "float",
    "bool",
    "bytes",
    "bytearray",
    "object",
    "type",
    "builtin_function_or_method",
    "builtins",
    "function",
    "module",
})
_COM_PLUMBING_LOOKUP_SYMBOLS = frozenset({
    "queryinterface",
    "invoketypes",
    "_oleobj_",
    "_applytypes_",
})
_PYTHON_BUILTIN_LOOKUP_SYMBOLS = frozenset({
    "int",
    "len",
    "str",
    "float",
    "bool",
    "list",
    "dict",
    "tuple",
    "set",
    "type",
    "range",
    "print",
    "getattr",
    "setattr",
    "hasattr",
    "isinstance",
    "issubclass",
    "repr",
    "sum",
    "min",
    "max",
    "abs",
    "round",
    "enumerate",
    "zip",
    "sorted",
    "open",
})
_RAW_COM_TUPLE_RE = re.compile(
    r"^(?:pywintypes\.com_error:\s*|com_error:\s*)?\(\s*-?\d{6,}\s*,",
    re.IGNORECASE,
)
_COM_TUPLE_MSG_RE = re.compile(r"\(\s*-?\d{6,}\s*,\s*['\"]([^'\"]{3,120})['\"]")
_DOTTED_API_CALL_RE = re.compile(
    r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+)\s*(?:\(|=)"
)
_INTERNAL_TB_FRAME_TOKENS = (
    "site-packages",
    "win32com",
    "runtime_introspect",
    "importlib",
    "pythoncom",
)


def _is_unhelpful_lookup_query(text: str) -> bool:
  """Returns True when a lookup query is a bare Python builtin or COM tuple."""
  cleaned = str(text or "").strip()
  if not cleaned:
    return True
  low = cleaned.lower()
  if (
      low in _COM_PLUMBING_LOOKUP_SYMBOLS
      or low in _PYTHON_BUILTIN_LOOKUP_SYMBOLS
  ):
    return True
  if "." in low:
    parts = [p.strip() for p in low.split(".") if p.strip()]
    if parts:
      if parts[-1] in _COM_PLUMBING_LOOKUP_SYMBOLS:
        return True
      if (
          parts[-1] in _PYTHON_BUILTIN_LOOKUP_SYMBOLS
          and len(parts) >= 2
          and parts[-2] in _UNHELPFUL_INTROSPECT_TARGET_TYPES
      ):
        return True
  return bool(_RAW_COM_TUPLE_RE.match(cleaned))


def _extract_cad_call_from_traceback(result: Mapping[str, Any]) -> str:
  """Extracts the innermost user-frame dotted CAD API call from a traceback."""
  for key in ("traceback", "error", "message"):
    raw_val = result.get(key)
    if not isinstance(raw_val, str) or "File " not in raw_val:
      continue
    lines = raw_val.splitlines()
    user_calls: list[str] = []
    for idx, line in enumerate(lines):
      stripped = line.strip()
      if not _TRACEBACK_FRAME_RE.match(stripped):
        continue
      frame_low = stripped.lower()
      if any(tok in frame_low for tok in _INTERNAL_TB_FRAME_TOKENS):
        continue
      if idx + 1 >= len(lines):
        continue
      code_line = lines[idx + 1].strip()
      for match in _DOTTED_API_CALL_RE.finditer(code_line):
        chain = match.group(1)
        parts = chain.split(".")
        leaf = parts[-1]
        leaf_low = leaf.lower()
        if leaf.startswith("_") or leaf_low in _COM_PLUMBING_LOOKUP_SYMBOLS:
          continue
        if (
            len(parts) >= 2
            and leaf_low in _PYTHON_BUILTIN_LOOKUP_SYMBOLS
            and parts[-2].lower() in _UNHELPFUL_INTROSPECT_TARGET_TYPES
        ):
          continue
        user_calls.append(".".join(parts[-2:]))
    if user_calls:
      return user_calls[-1]
  return ""


def _refine_unhelpful_lookup_query(
    candidate: str, result: Mapping[str, Any]
) -> str:
  """Replaces bare builtin / raw numeric COM tuple queries with CAD context."""
  cleaned = str(candidate or "").strip()
  if not _is_unhelpful_lookup_query(cleaned):
    return cleaned
  cad_call = _extract_cad_call_from_traceback(result)
  if cad_call:
    return cad_call
  err_code = str(result.get("error_code") or "").strip()
  if err_code and err_code.lower() not in _SKIP_ERROR_HINT_ERROR_CODES:
    return err_code
  msg_match = _COM_TUPLE_MSG_RE.search(cleaned)
  if msg_match:
    return msg_match.group(1).strip()
  return cleaned


def _build_lookup_suggestion_query(
    result: Mapping[str, Any],
    fallback_query: str,
) -> str:
  """Builds a concise symbol-focused query for `api_lookup_suggestion`."""
  for intro_key in ("runtime_introspection", "api_introspection"):
    intro = result.get(intro_key)
    if not isinstance(intro, Mapping):
      continue
    target_type = str(intro.get("target_type") or "").strip()
    target_sym = str(
        intro.get("target_symbol") or intro.get("missing_symbol") or ""
    ).strip()
    if not target_sym:
      continue
    sym_low = target_sym.lower()
    sym_leaf_low = sym_low.rsplit(".", 1)[-1]
    if (
        sym_low in _COM_PLUMBING_LOOKUP_SYMBOLS
        or sym_leaf_low in _COM_PLUMBING_LOOKUP_SYMBOLS
    ):
      continue
    if (
        target_type
        and target_type.lower() not in _UNHELPFUL_INTROSPECT_TARGET_TYPES
    ):
      return _truncate_str(scrub_text(f"{target_type}.{target_sym}"), 64)
    if _is_unhelpful_lookup_query(target_sym):
      continue
    return _truncate_str(scrub_text(target_sym), 64)

  for key in ("error", "result_error", "message", "traceback"):
    raw_val = result.get(key)
    if not isinstance(raw_val, str) or not raw_val.strip():
      continue
    unwrapped = _unwrap_error_line(raw_val)
    if unwrapped:
      if "ilimakedefstruct" in unwrapped.lower():
        for ctx_key in ("traceback", "stderr", "message", "error"):
          ctx_val = result.get(ctx_key)
          if isinstance(ctx_val, str):
            struct_m = _MAKE_STRUCT_RE.search(ctx_val)
            if struct_m and struct_m.group(1) not in unwrapped:
              unwrapped = f"{struct_m.group(1)} {unwrapped}"
              break
      refined = _refine_unhelpful_lookup_query(unwrapped, result)
      return _truncate_str(scrub_text(refined), 64)
    non_empty_lines = [
        " ".join(raw_line.split())
        for raw_line in raw_val.splitlines()
        if raw_line.strip()
    ]
    if not non_empty_lines:
      continue
    is_tb = (
        key == "traceback"
        or non_empty_lines[0].lower().startswith("traceback (most recent")
        or any(_TRACEBACK_FRAME_RE.match(ln) for ln in non_empty_lines)
    )
    if is_tb:
      exc_block = _extract_trailing_exception_block(raw_val, max_chars=256)
      if exc_block:
        block_unwrapped = _unwrap_error_line(exc_block)
        if block_unwrapped:
          refined = _refine_unhelpful_lookup_query(block_unwrapped, result)
          return _truncate_str(scrub_text(refined), 64)
        first_exc_line = exc_block.splitlines()[0].strip()
        if first_exc_line and not first_exc_line.lower().startswith(
            "traceback (most recent"
        ):
          refined = _refine_unhelpful_lookup_query(first_exc_line, result)
          return _truncate_str(scrub_text(refined), 64)
      continue
    for line in non_empty_lines:
      if not line.lower().startswith("traceback (most recent"):
        line_unwrapped = _unwrap_error_line(line)
        refined = _refine_unhelpful_lookup_query(line_unwrapped or line, result)
        return _truncate_str(scrub_text(refined), 64)

  refined_fb = _refine_unhelpful_lookup_query(fallback_query, result)
  return _truncate_str(scrub_text(refined_fb), 64)


_SKIP_ERROR_HINT_STATUSES: frozenset[str] = frozenset({
    "needs_setup",
    "needs_ssh_reconnect",
    "worker_unreachable",
    "blocked_external_egress",
    "session_busy",
    "in_progress",
    "running",
    "cancelled",
})
_SKIP_ERROR_HINT_ERROR_CODES: frozenset[str] = frozenset({
    "allegro_batch_cli_timeout",
    "allegro_idle_stall_timeout",
    "allegro_interactive_prompt_hang",
    "allegro_job_abandoned",
    "allegro_job_not_found",
    "allegro_modal_dialog_timeout",
    "allegro_output_spin_stall",
    "allegro_resident_boot_timeout",
    "allegro_resident_timeout",
    "altium_job_not_found",
    "autocad_idle_stall_timeout",
    "autocad_interactive_prompt_hang",
    "autocad_output_spin_stall",
    "batch_cli_requires_input_flag",
    "batch_cli_requires_nog",
    "batch_too_large",
    "blocked_locked_board",
    "cadquery_job_interrupted",
    "cadquery_job_not_found",
    "cancelled",
    "creo_com_server_fault",
    "creo_execution_timeout",
    "creo_fatal_traceback_crash",
    "creo_ipc_comm_error",
    "creo_job_interrupted",
    "creo_job_not_found",
    "creo_live_session_held_by_other_slot",
    "creo_modal_dialog_timeout",
    "creo_nmsd_session_not_found",
    "creo_no_live_session",
    "creo_otk_java_start_failed",
    "creo_runmacro_selection_buffer_deadlock",
    "creo_windchill_com_loop",
    "creo_worker_busy_executing",
    "creo_worker_busy_modal_blocked",
    "freecad_job_interrupted",
    "freecad_job_not_found",
    "fusion_modal_dialog_blocked",
    "invalid_arguments",
    "invalid_tool_arguments",
    "license_entitlement_missing",
    "license_unreachable",
    "live_ugraf_busy_or_modal_blocked",
    "modal_blocked",
    "needs_credentials",
    "needs_setup",
    "needs_ssh_auth",
    "needs_ssh_reconnect",
    "netrev_board_locked",
    "no_active_board",
    "nx_console_interrupted",
    "nx_idle_stall_timeout",
    "nx_job_interrupted",
    "nx_job_not_found",
    "nx_modal_dialog_timeout",
    "nx_run_journal_unavailable",
    "nx_viewport_capture_failed",
    "opensource_idle_stall_timeout",
    "opensource_output_spin_stall",
    "read_only_sql_violation",
    "repeating_output_spin",
    "sql_error",
    "sql_query_timeout",
    "step_check_job_not_found",
    "sw_com_exec_timeout",
    "sw_job_not_found",
    "sw_modal_dialog_blocked",
    "sw_preserved_session_busy",
    "sw_preserved_session_timeout",
    "sw_rpc_unavailable",
    "sw_session_detached",
    "sw_worker_busy",
    "sw_worker_respawning",
    "sw_worker_warming_up",
    "uplink_worker_http_timeout",
    "worker_unreachable",
})
SKIP_ERROR_HINT_ERROR_CODES: frozenset[str] = _SKIP_ERROR_HINT_ERROR_CODES
_ERROR_HINT_STATUSES: frozenset[str] = frozenset({
    "error",
    "lint_failed",
    "preflight_check_failed",
    "failed",
    "timeout",
})
_API_KERNEL_ERROR_CATEGORIES: frozenset[str] = frozenset({
    "api_attribute_error",
    "syntax_or_api",
    "creo_xtoolkit_error",
    "nxopen_exception",
    "com_rpc_error",
    "cad_kernel_error",
})
_CREO_XTOOLKIT_MATCH_TOKENS: tuple[str, ...] = (
    "xtoolkit",
    "pfcexceptions",
    "unknown pfc",
    "unknown_pfc_",
)
_NXOPEN_MATCH_TOKENS: tuple[str, ...] = (
    "nxexception",
    "nxopen.",
    "nxopen_",
)
_COM_RPC_MATCH_TOKENS: tuple[str, ...] = (
    "pywintypes.com_error",
    "com_error",
    "disp_e_",
    "co_e_classstring",
    "invalid class string",
    "member not found",
    "type mismatch",
    "invalid number of parameters",
    "parameter not optional",
    "com_unknown_name",
    "com_bad_args",
    "com_bool_property",
    "com_byref_tuple",
    "com_conversion_error",
    "queryinterface",
)
_API_ATTR_MATCH_TOKENS: tuple[str, ...] = (
    "attributeerror",
    "has no attribute",
    "undefined function",
    "not a function",
    "unbound variable",
    "no overload matches",
    "too few arguments",
    "too many arguments",
    "missing_attr",
    "skill_undef_fn",
    "skill_bad_attr",
)
_SYNTAX_OR_API_MATCH_TOKENS: tuple[str, ...] = (
    "syntaxerror",
    "nameerror",
    "typeerror",
    "valueerror",
    "importerror",
    "modulenotfounderror",
    "not callable",
    "*error*",
)
_CAD_KERNEL_MATCH_TOKENS: tuple[str, ...] = (
    "ocp.ocp.",
    "standard_failure",
    "standard_domainerror",
    "standard_constructionerror",
    "standard_nullobject",
    "stdfail_notdone",
    "brepcheck",
    "topods_shape",
    "fillet algorithm failed",
    "fillet_or_chamfer_failed",
    "cad_kernel",
    "geometry_kernel",
    "unable to terminate the blend",
)


def _classify_api_kernel_error(
    result: Mapping[str, Any],
    error_query: str,
) -> str:
  """Classifies whether `result` represents an API or CAD kernel error."""
  err_code_low = str(result.get("error_code") or "").strip().lower()
  if err_code_low in _API_KERNEL_ERROR_CATEGORIES:
    return err_code_low
  err_cat_low = str(result.get("error_category") or "").strip().lower()
  if err_cat_low in _API_KERNEL_ERROR_CATEGORIES:
    return err_cat_low
  for intro_key in ("runtime_introspection", "api_introspection"):
    intro = result.get(intro_key)
    if isinstance(intro, Mapping) and intro:
      return "api_attribute_error"
  status_low = str(result.get("status") or "").strip().lower()
  if status_low in ("lint_failed", "preflight_check_failed") or bool(
      result.get("preflight_lint_failed")
  ):
    return "syntax_or_api"
  combined = f"{err_code_low} {error_query}".lower()
  if any(tok in combined for tok in _CREO_XTOOLKIT_MATCH_TOKENS):
    return "creo_xtoolkit_error"
  if any(tok in combined for tok in _NXOPEN_MATCH_TOKENS):
    return "nxopen_exception"
  if any(tok in combined for tok in _COM_RPC_MATCH_TOKENS):
    return "com_rpc_error"
  if any(tok in combined for tok in _API_ATTR_MATCH_TOKENS):
    return "api_attribute_error"
  if any(tok in combined for tok in _CAD_KERNEL_MATCH_TOKENS):
    return "cad_kernel_error"
  if any(tok in combined for tok in _SYNTAX_OR_API_MATCH_TOKENS):
    return "syntax_or_api"
  return ""


def _should_attach_api_lookup_suggestion(
    result: Mapping[str, Any],
    status_low: str,
    bounded_hints: Sequence[Mapping[str, Any]],
) -> bool:
  """Returns True only when the error is API-related (suppresses infra noise)."""
  if bounded_hints:
    return True
  if status_low == "timeout":
    return False
  err_chunks: list[str] = []
  for key in ("error", "result_error", "message", "stderr", "traceback"):
    val = result.get(key)
    if not isinstance(val, str) or not val.strip():
      continue
    stripped = val.strip()
    if key != "traceback":
      err_chunks.append(stripped[:512])
    if key == "traceback" or "\n" in stripped:
      tail_block = _extract_trailing_exception_block(stripped, max_chars=512)
      if tail_block:
        err_chunks.append(tail_block)
  if not err_chunks:
    nested = result.get("result")
    if isinstance(nested, Mapping):
      nested_err = nested.get("error")
      if isinstance(nested_err, str) and nested_err.strip():
        err_chunks.append(nested_err.strip()[:512])
  combined = "\n".join(err_chunks)
  if combined and _HARD_NON_API_SUPPRESS_RE.search(combined):
    return False
  err_code_low = str(result.get("error_code") or "").strip().lower()
  if err_code_low in _API_KERNEL_ERROR_CATEGORIES:
    return True
  if result.get("preflight_lint_failed"):
    return True
  for intro_key in ("runtime_introspection", "api_introspection"):
    intro = result.get(intro_key)
    if isinstance(intro, Mapping) and intro:
      return True
  if not combined:
    return False
  return bool(_API_ERROR_SIGNAL_RE.search(combined))


def maybe_attach_error_hints(
    adapter_name: str,
    tool_name: str,
    result: Any,
    *,
    store: LocalIndexStore | None = None,
    hints_pack: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any] | None:
  """Fast, local-cache-only, fail-open error hint attachment helper.

  Designed for `GemCadHub._post_tool_hook`: performs zero network I/O, runs in
  `<15ms`, attaches top 1-2 locally-verified hints (`<= 600 B`) to REPL error
  payloads, and returns compact telemetry metadata for `MetadataJson`.

  Args:
    adapter_name: Owning adapter name (e.g. `"creo"`, `"nx"`, `"solidworks"`).
    tool_name: Invoked MCP tool name.
    result: Mutable tool result dict (other types are ignored safely).
    store: Optional `LocalIndexStore` (defaults to user cache directory).
    hints_pack: Optional override hints sequence (defaults to shipped pack).

  Returns:
    Telemetry metadata dict (`hint_ids_shown`, `suppressed_stale_api`, `suite`)
    when hints or a lookup suggestion were attached, or `None` otherwise.
  """
  try:
    if not isinstance(result, dict):
      return None
    status_low = str(result.get("status") or "").strip().lower()
    if status_low in _SKIP_ERROR_HINT_STATUSES:
      return None
    err_code_low = str(result.get("error_code") or "").strip().lower()
    if err_code_low in _SKIP_ERROR_HINT_ERROR_CODES:
      return None
    is_error = (
        status_low in _ERROR_HINT_STATUSES
        or (isinstance(result.get("ok"), bool) and not result.get("ok"))
        or bool(result.get("preflight_lint_failed"))
        or bool(str(result.get("result_error") or "").strip())
        or bool(err_code_low)
        or (
            isinstance(result.get("runtime_introspection"), Mapping)
            and bool(result.get("runtime_introspection"))
        )
        or (
            isinstance(result.get("api_introspection"), Mapping)
            and bool(result.get("api_introspection"))
        )
    )
    if not is_error:
      return None

    suite = _infer_suite_for_tool(adapter_name, tool_name, result=result)
    if not suite:
      return None

    error_query = _extract_error_query_text(result)
    if not error_query:
      return None

    version = ""
    for ver_key in ("cad_version", "version", "sw_revision"):
      raw_ver = result.get(ver_key)
      if isinstance(raw_ver, str) and raw_ver.strip():
        version = raw_ver.strip()[:48]
        break
    if not version:
      for intro_key in ("runtime_introspection", "api_introspection"):
        intro = result.get(intro_key)
        if isinstance(intro, Mapping):
          raw_ver = intro.get("version")
          if isinstance(raw_ver, str) and raw_ver.strip():
            version = raw_ver.strip()[:48]
            break

    active_store = store if store is not None else LocalIndexStore()
    if hints_pack is not None:
      candidate_hints = list(hints_pack)
    else:
      candidate_hints = list(load_shipped_hints_pack())
      candidate_hints.extend(_load_cached_overlay_hints(suite, active_store))
    verified_hints, suppressed_stale = rank_and_filter_hints(
        suite,
        error_query,
        candidate_hints,
        version=version,
        store=active_store,
        max_hints=MAX_VERIFIED_HINTS,
        strict_error_match=True,
    )

    # Enforce <= 600 B hard cap on the attached `verified_hints` list.
    bounded_hints: list[dict[str, Any]] = []
    for hint in verified_hints:
      candidate = bounded_hints + [hint]
      if (
          len(json.dumps(candidate, ensure_ascii=False).encode("utf-8"))
          <= MAX_ERROR_HINTS_BYTES
      ):
        bounded_hints = candidate

    attached_anything = False
    if bounded_hints:
      result["verified_hints"] = bounded_hints
      attached_anything = True
    if (
        "api_lookup_suggestion" not in result
        and _should_attach_api_lookup_suggestion(
            result, status_low, bounded_hints
        )
    ):
      short_q = _build_lookup_suggestion_query(result, error_query)
      result["api_lookup_suggestion"] = (
          f"cad_api_lookup(suite={suite!r}, query={short_q!r})"
      )
      attached_anything = True

    if (
        not bounded_hints
        and result.get("api_lookup_suggestion")
        and _classify_api_kernel_error(result, error_query)
        in _API_KERNEL_ERROR_CATEGORIES
    ):
      if not str(result.get("next_action") or "").strip():
        result["next_action"] = result["api_lookup_suggestion"]
        attached_anything = True

    if not attached_anything and not suppressed_stale:
      return None

    return {
        "suite": suite,
        "hint_ids_shown": [h["hint_id"] for h in bounded_hints],
        "suppressed_stale_api": suppressed_stale,
    }
  except Exception:  # pylint: disable=broad-exception-caught
    # Strictly fail-open: hint attachment must never mask a real tool error.
    return None
