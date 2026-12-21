"""Strictly read-only, fail-open live runtime introspection for CAD REPLs.

Provides bounded (<200ms, <=8 matches, <=4 signatures, <=1536 B JSON) error
introspection across Python (Build123d, CadQuery, NXOpen), COM (SolidWorks,
Creo via ITypeInfo metadata only), and Allegro SKILL (fuzzy ranker and payload
formatter).

Pure standard library, Python >= 3.10, zero external dependencies.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Mapping, Sequence
import difflib
import dis
import fnmatch
import inspect
import json
import linecache
import re
import textwrap
import time
import types
from typing import Any

DEFAULT_BUDGET_S = 0.18
MAX_BUDGET_S = 0.195
MAX_CLOSEST_MATCHES = 8
MAX_SIGNATURES = 4
MAX_PAYLOAD_BYTES = 1536
MAX_COM_FUNCS = 512
MAX_COM_VARS = 256
MAX_DOC_SIG_CHARS = 320
MAX_SINGLE_SIG_CHARS = 240
MAX_FINGERPRINT_PART_CHARS = 64

DEFAULT_USER_FILENAMES = (
    "<ocp_user_code>",
    "<gemcad_live>",
    "*payload_*.py",
    "<nxopen_*journal>",
    "<worker_*_exec>",
    "<creo_exec*>",
    "<string>",
)

# COM HRESULTs (unsigned 32-bit) where the remote server is busy, hung,
# disconnected, or crashed; introspection must skip immediately.
SKIP_COM_HRESULTS = frozenset({
    0x8001010A,  # RPC_E_SERVERCALL_RETRYLATER
    0x80010001,  # RPC_E_CALL_REJECTED
    0x800706BA,  # RPC_S_SERVER_UNAVAILABLE
    0x800706BE,  # RPC_S_CALL_FAILED
    0x80010108,  # RPC_E_DISCONNECTED
    0x80010105,  # RPC_E_SERVERFAULT
    0x8000FFFF,  # E_UNEXPECTED
})

DISP_E_TYPEMISMATCH = 0x80020005
DISP_E_UNKNOWNNAME = 0x80020006
DISP_E_BADPARAMCOUNT = 0x8002000E
DISP_E_PARAMNOTOPTIONAL = 0x8002000F

_COM_ERROR_KIND_BY_HRESULT = types.MappingProxyType({
    DISP_E_UNKNOWNNAME: "com_unknown_name",
    DISP_E_TYPEMISMATCH: "com_bad_args",
    DISP_E_BADPARAMCOUNT: "com_bad_args",
    DISP_E_PARAMNOTOPTIONAL: "com_bad_args",
})

_COM_HRESULT_LABEL = types.MappingProxyType({
    DISP_E_UNKNOWNNAME: "DISP_E_UNKNOWNNAME",
    DISP_E_TYPEMISMATCH: "DISP_E_TYPEMISMATCH",
    DISP_E_BADPARAMCOUNT: "DISP_E_BADPARAMCOUNT",
    DISP_E_PARAMNOTOPTIONAL: "DISP_E_PARAMNOTOPTIONAL",
})

# Standard COM VARIANT type tags (VT_*) for ITypeInfo parameter formatting.
_VT_TYPE_NAMES = types.MappingProxyType({
    0: "empty",
    1: "null",
    2: "int16",
    3: "int32",
    4: "float",
    5: "double",
    6: "currency",
    7: "date",
    8: "str",
    9: "IDispatch",
    10: "scode",
    11: "bool",
    12: "variant",
    13: "IUnknown",
    14: "decimal",
    16: "int8",
    17: "uint8",
    18: "uint16",
    19: "uint32",
    20: "int64",
    21: "uint64",
    22: "int",
    23: "uint",
    24: "void",
    25: "hresult",
    26: "ptr",
    27: "safearray",
    28: "carray",
    29: "userdefined",
    30: "lpstr",
    31: "lpwstr",
})

_PARAMFLAG_FIN = 0x1
_PARAMFLAG_FOUT = 0x2
_PARAMFLAG_FOPT = 0x10

# Base IUnknown / IDispatch methods filtered out when enumerating COM ITypeInfo
# so suggestions focus on actual CAD interface methods/properties.
_COM_BASE_METHODS = frozenset({
    "QueryInterface",
    "AddRef",
    "Release",
    "GetTypeInfoCount",
    "GetTypeInfo",
    "GetIDsOfNames",
    "Invoke",
})
_COM_WRAPPER_SKIP_BASE_NAMES = frozenset({
    "object",
    "CDispatch",
    "DispatchBaseClass",
    "CoClassBaseClass",
})
_COM_WRAPPER_HELPER_METHODS = frozenset({
    "get",
    "keys",
    "items",
    "values",
})

# Generic identifier words excluded from head-noun boosting in _rank_candidates.
_GENERIC_HEAD_WORDS = frozenset({
    "add",
    "all",
    "by",
    "count",
    "create",
    "data",
    "delete",
    "ex",
    "for",
    "get",
    "has",
    "in",
    "info",
    "is",
    "item",
    "items",
    "list",
    "mode",
    "new",
    "object",
    "objects",
    "of",
    "on",
    "option",
    "remove",
    "set",
    "to",
    "type",
    "value",
})

_NAME_ERROR_RE = re.compile(r"name '([A-Za-z_][A-Za-z0-9_]*)' is not defined")
_ATTR_ERROR_RE = re.compile(r"has no attribute '([A-Za-z_][A-Za-z0-9_]*)'")
_COM_PROP_SET_ERROR_RE = re.compile(
    r"^Property\s+'([^']+)\.([A-Za-z_][A-Za-z0-9_]*)'\s+can\s+not\s+be\s+set\.?$"
)
_READONLY_ATTR_ERROR_RES = (
    re.compile(
        r"attribute '([A-Za-z_][A-Za-z0-9_]*)' of '[^']+' objects? is not"
        r" writable"
    ),
    re.compile(
        r"property '([A-Za-z_][A-Za-z0-9_]*)' of '[^']+' object has no setter"
    ),
    re.compile(r"can't set attribute '([A-Za-z_][A-Za-z0-9_]*)'"),
    re.compile(
        r"attribute '([A-Za-z_][A-Za-z0-9_]*)' of '[^']+' objects? is read-only"
    ),
)
_COM_ATTR_ERROR_RE = re.compile(
    r"^(?:<[^>]+>|'[^']+'|[A-Za-z_][A-Za-z0-9_]*"
    r"(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\.([A-Za-z_][A-Za-z0-9_]*)$"
)
_TYPE_ERROR_CALLABLE_RE = re.compile(
    r"(?:^|[\s:>])\.?([A-Za-z_][A-Za-z0-9_.]*)\(\)(?:[:\s]+|$)"
)
_TYPE_ERROR_CALL_ARG_RE = re.compile(
    r"(?:takes \d+ positional|got an unexpected keyword argument|"
    r"missing \d+ required|incompatible function arguments|"
    r"incompatible constructor arguments|no overload matches|"
    r"expected at (?:most|least) \d+ arguments?|got multiple values for"
    r" argument|object is not callable|parameter is invalid|"
    r"expecting [A-Za-z0-9_.]{1,80} type|argument \d+ of type|"
    r"must be [A-Za-z0-9_.\s]{1,80}, not |cannot convert)",
    re.IGNORECASE,
)
_TYPE_ERROR_SETTER_TYPE_RE = re.compile(
    r"(?:parameter is invalid|expecting [A-Za-z0-9_.]{1,80} type|"
    r"argument \d+ of type|must be [A-Za-z0-9_.\s]{1,80}, not |cannot convert)",
    re.IGNORECASE,
)
_CAMEL_WORD_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_LINE_ATTR_CHAIN_RE = re.compile(
    r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)"
)
_DOC_OVERLOAD_LINE_RE = re.compile(
    r"^\s*(?:\d+\.\s+)?([A-Za-z_][A-Za-z0-9_.]*\s*\([^)]*\)(?:\s*->\s*[^\n]+)?)"
)
_PYBIND_NAMELESS_OVERLOAD_RE = re.compile(r"^\d+\.\s+(\(.+)$")
_FINGERPRINT_SANITIZE_RE = re.compile(r"[^A-Za-z0-9_.-]+")
_TRAILING_VERSION_DIGITS_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*?)(\d*)$")
_GENERIC_STAR_ARGS_RE = re.compile(
    r"\(\s*(?:self\s*,\s*)?\*args(?:\s*:\s*[^,)]+)?"
    r"(?:\s*,\s*\*\*kwargs(?:\s*:\s*[^)]+)?)?\s*\)"
)

_MISSING = object()
_DESCRIPTOR_TYPES = (
    property,
    types.GetSetDescriptorType,
    types.MemberDescriptorType,
)
_CHAIN_DESCRIPTOR_TYPES = _DESCRIPTOR_TYPES + (
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
)
_DESCRIPTOR_ATTR_ERROR_TOKENS = (
    "'getset_descriptor' object has no attribute",
    "'member_descriptor' object has no attribute",
    "'method_descriptor' object has no attribute",
    "'wrapper_descriptor' object has no attribute",
    "'property' object has no attribute",
)
_DIRECT_CALLABLE_TYPES = (
    types.FunctionType,
    types.MethodType,
    types.BuiltinFunctionType,
    types.BuiltinMethodType,
    type,
)
_MAX_FUZZY_POOL = 1500
_FUZZY_CHUNK_SIZE = 500


def _normalize_hresult(hresult: int | None) -> int | None:
  """Converts a signed or unsigned 32-bit COM HRESULT to unsigned 32-bit."""
  if hresult is None or isinstance(hresult, bool):
    return None
  try:
    return int(hresult) & 0xFFFFFFFF
  except (TypeError, ValueError):
    return None


def is_rpc_or_crash_hresult(hresult: int | None) -> bool:
  """Returns True if `hresult` indicates a hung, busy, or dead COM server."""
  normalized = _normalize_hresult(hresult)
  return normalized is not None and normalized in SKIP_COM_HRESULTS


def _sanitize_fingerprint_part(value: str) -> str:
  """Strips paths and unsafe characters from a fingerprint component."""
  raw = str(value or "").strip()
  if "/" in raw or "\\" in raw:
    raw = raw.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1]
  stripped = raw.strip("./\\")
  cleaned = _FINGERPRINT_SANITIZE_RE.sub("_", stripped)
  cleaned = cleaned.strip(".")
  return cleaned[:MAX_FINGERPRINT_PART_CHARS]


def build_error_fingerprint(
    engine: str,
    target_type: str,
    target_symbol: str,
    error_kind: str,
) -> str:
  """Builds a stable, path-free error fingerprint string.

  Format: `<suite>:<target_type>.<target_symbol>:<error_kind>` (or
  `<suite>:<target_symbol>:<error_kind>` when `target_type` is empty).

  Args:
    engine: CAD engine / suite name (e.g. "build123d", "solidworks").
    target_type: Receiver or interface type name, or empty string.
    target_symbol: Missing or miscalled attribute/method/function name.
    error_kind: Error kind or COM HRESULT label.

  Returns:
    Sanitized fingerprint containing no file paths or user data.
  """
  suite_part = _sanitize_fingerprint_part(engine) or "unknown"
  type_part = _sanitize_fingerprint_part(target_type)
  sym_part = _sanitize_fingerprint_part(target_symbol) or "unknown"
  kind_part = _sanitize_fingerprint_part(error_kind) or "error"
  target_part = f"{type_part}.{sym_part}" if type_part else sym_part
  return f"{suite_part}:{target_part}:{kind_part}"


def _deadline_from_budget(budget_s: float) -> tuple[float, float]:
  """Returns `(start_ts, deadline_ts)` clamped to `< 200ms`."""
  start_ts = time.monotonic()
  clamped = max(0.0, min(float(budget_s), MAX_BUDGET_S))
  return start_ts, start_ts + clamped


def _rank_candidates(
    target: str,
    candidates: Sequence[str],
    *,
    max_matches: int,
    deadline: float,
) -> tuple[list[str], bool]:
  """Fuzzy-ranks `candidates` against `target` within `deadline`."""
  limit = max(0, min(int(max_matches), MAX_CLOSEST_MATCHES))
  if not target or not candidates or limit == 0:
    return [], False
  if time.monotonic() > deadline:
    return [], True

  include_private = target.startswith("_")
  seen: set[str] = set()
  unique_cands: list[str] = []
  truncated = False
  for idx, cand in enumerate(candidates):
    if (idx & 255) == 0 and time.monotonic() > deadline:
      truncated = True
      break
    if not isinstance(cand, str) or not cand or cand == target:
      continue
    if not include_private and cand.startswith("_"):
      continue
    if cand not in seen:
      seen.add(cand)
      unique_cands.append(cand)

  if not unique_cands:
    return [], truncated
  if time.monotonic() > deadline:
    return [], True

  ranked: list[str] = []
  ranked_set: set[str] = set()

  def _add(name: str) -> None:
    if name != target and name not in ranked_set and len(ranked) < limit:
      ranked_set.add(name)
      ranked.append(name)

  # 1. Exact case-insensitive match first (very common in COM / SKILL casing).
  target_low = target.lower()
  for idx, cand in enumerate(unique_cands):
    if (idx & 511) == 0 and time.monotonic() > deadline:
      truncated = True
      break
    if cand.lower() == target_low:
      _add(cand)

  # 1.5. Exact getter/setter counterparts (e.g. Name -> GetName/SetName,
  #      GetModel -> Model).
  if len(ranked) < limit and time.monotonic() <= deadline:
    counterparts: set[str] = {f"get{target_low}", f"set{target_low}"}
    if (
        target_low.startswith(("get", "set"))
        and len(target_low) > 3
        and target_low[3:].isalpha()
    ):
      base_low = target_low[3:]
      counterparts.update({base_low, f"get{base_low}", f"set{base_low}"})
    counterpart_hits: list[str] = []
    for idx, cand in enumerate(unique_cands):
      if (idx & 511) == 0 and time.monotonic() > deadline:
        truncated = True
        break
      if cand.lower() in counterparts:
        counterpart_hits.append(cand)
    for cand in sorted(counterpart_hits):
      _add(cand)

  # 2. Versioned sibling / prefix matches, ranked by similarity.
  ver_match = _TRAILING_VERSION_DIGITS_RE.match(target)
  stem_low = ver_match.group(1).lower() if ver_match else target_low
  if (
      len(stem_low) >= 4
      and len(ranked) < limit
      and time.monotonic() <= deadline
  ):
    prefix_hits: list[tuple[float, str]] = []
    for idx, cand in enumerate(unique_cands):
      if (idx & 255) == 0 and time.monotonic() > deadline:
        truncated = True
        break
      cand_low = cand.lower()
      if cand_low.startswith(stem_low):
        ratio = difflib.SequenceMatcher(None, target_low, cand_low).ratio()
        prefix_hits.append((ratio, cand))
    prefix_hits.sort(key=lambda item: (-item[0], item[1]))
    for _, cand in prefix_hits:
      _add(cand)

  # 2.5. Compound CamelCase/snake_case head-noun matches (e.g. FastenerFit ->
  #      HoleFit ahead of FastenerType2; GetBox -> GetBodyBox).
  target_ordered_words = _split_identifier_words_ordered(target)
  if (
      len(target_ordered_words) >= 2
      and len(ranked) < limit
      and len(unique_cands) <= _MAX_FUZZY_POOL
      and time.monotonic() <= deadline
  ):
    target_head = target_ordered_words[-1]
    if target_head not in _GENERIC_HEAD_WORDS:
      target_word_set = set(target_ordered_words)
      head_hits: list[tuple[int, float, str]] = []
      for idx, cand in enumerate(unique_cands):
        if (idx & 255) == 0 and time.monotonic() > deadline:
          truncated = True
          break
        cand_words = _split_identifier_words_ordered(cand)
        if not cand_words or cand_words[-1] != target_head:
          continue
        overlap = len(target_word_set & set(cand_words))
        ratio = difflib.SequenceMatcher(None, target_low, cand.lower()).ratio()
        head_hits.append((overlap, ratio, cand))
      head_hits.sort(key=lambda item: (-item[0], -item[1], item[2]))
      for _, _, cand in head_hits:
        _add(cand)

  # 3. Bound fuzzy pool for huge candidate lists (e.g. 15k+ SKILL symbols)
  #    using tiered buckets up to deadline, then score across chunks.
  fuzzy_pool = unique_cands
  if len(unique_cands) > _MAX_FUZZY_POOL and len(ranked) < limit:
    tier1: list[str] = []
    tier2: list[str] = []
    tier3: list[str] = []
    prefix2 = target_low[:2]
    prefix4 = stem_low[:4] if len(stem_low) >= 4 else target_low[:4]
    min_len = max(1, len(target_low) // 2)
    max_len = len(target_low) * 2 + 4
    for idx, cand in enumerate(unique_cands):
      if (idx & 511) == 0 and time.monotonic() > deadline:
        truncated = True
        break
      cand_low = cand.lower()
      if not (min_len <= len(cand_low) <= max_len):
        continue
      if len(prefix4) >= 4 and (
          cand_low.startswith(prefix4) or prefix4 in cand_low
      ):
        if len(tier1) < _MAX_FUZZY_POOL:
          tier1.append(cand)
      elif len(target_low) >= 3 and target_low[:3] in cand_low:
        if len(tier2) < _MAX_FUZZY_POOL:
          tier2.append(cand)
      elif cand_low.startswith(prefix2):
        if len(tier3) < _MAX_FUZZY_POOL:
          tier3.append(cand)
    combined = tier1 + tier2 + tier3
    fuzzy_pool = (
        combined[:_MAX_FUZZY_POOL]
        if combined
        else unique_cands[:_MAX_FUZZY_POOL]
    )
    if len(unique_cands) > len(fuzzy_pool):
      truncated = True

  if len(ranked) < limit and time.monotonic() <= deadline:
    scored_hits: dict[str, float] = {}
    for start in range(0, len(fuzzy_pool), _FUZZY_CHUNK_SIZE):
      if time.monotonic() > deadline:
        truncated = True
        break
      chunk = fuzzy_pool[start : start + _FUZZY_CHUNK_SIZE]
      for match in difflib.get_close_matches(
          target, chunk, n=limit, cutoff=0.45
      ):
        ratio = difflib.SequenceMatcher(None, target, match).ratio()
        if ratio > scored_hits.get(match, -1.0):
          scored_hits[match] = ratio
      if time.monotonic() > deadline:
        truncated = True
        break
      low_to_orig: dict[str, str] = {}
      for cand in chunk:
        low_to_orig.setdefault(cand.lower(), cand)
      for low_match in difflib.get_close_matches(
          target_low, list(low_to_orig.keys()), n=limit, cutoff=0.45
      ):
        orig = low_to_orig[low_match]
        ratio = difflib.SequenceMatcher(None, target_low, low_match).ratio()
        if ratio > scored_hits.get(orig, -1.0):
          scored_hits[orig] = ratio
    for cand, _ in sorted(
        scored_hits.items(), key=lambda item: (-item[1], item[0])
    ):
      _add(cand)

  # 4. Substring fallback for short typos/prefixes.
  if len(ranked) < limit and len(target_low) >= 3:
    for idx, cand in enumerate(fuzzy_pool):
      if (idx & 511) == 0 and time.monotonic() > deadline:
        truncated = True
        break
      if target_low in cand.lower():
        _add(cand)

  return ranked[:limit], truncated


def _enforce_payload_budget(
    payload: dict[str, Any],
    *,
    max_bytes: int,
) -> dict[str, Any]:
  """Trims `payload` in-place so its serialized UTF-8 JSON is `<= max_bytes`."""
  cap = max(256, min(int(max_bytes), MAX_PAYLOAD_BYTES))

  def _serialized_len(obj: Mapping[str, Any]) -> int:
    return len(
        json.dumps(obj, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
    )

  if _serialized_len(payload) <= cap:
    return payload

  payload["truncated"] = True

  # 1. Trim individual signature lengths, then drop trailing signatures.
  sigs = list(payload.get("signatures") or [])
  if sigs:
    trimmed_sigs = [s[:160] for s in sigs]
    payload["signatures"] = trimmed_sigs
    while trimmed_sigs and _serialized_len(payload) > cap:
      trimmed_sigs.pop()
      payload["signatures"] = trimmed_sigs

  # 2. Drop trailing closest matches if still over cap.
  matches = list(payload.get("closest_matches") or [])
  while matches and _serialized_len(payload) > cap:
    matches.pop()
    payload["closest_matches"] = matches

  # 3. Iteratively shrink string metadata fields by actual serialized byte
  #    length (handles multi-byte ensure_ascii \\uXXXX / astral expansion).
  for key in (
      "version",
      "target_symbol",
      "target_type",
      "error_fingerprint",
      "error_kind",
      "engine",
  ):
    while _serialized_len(payload) > cap:
      val = payload.get(key)
      if not isinstance(val, str) or not val:
        break
      if len(val) == 1:
        payload[key] = ""
      else:
        payload[key] = val[: len(val) // 2]

  # 4. Last resort for tight caps: drop optional arg_error_index.
  if _serialized_len(payload) > cap and "arg_error_index" in payload:
    payload.pop("arg_error_index", None)

  return payload


def _matches_user_filename(
    filename: str,
    user_filenames: Sequence[str],
) -> bool:
  """Returns True if `filename` matches any configured user-code pattern."""
  if not filename:
    return False
  for pattern in user_filenames:
    if filename == pattern or fnmatch.fnmatch(filename, pattern):
      return True
  return False


def _find_innermost_user_traceback(
    tb: types.TracebackType | None,
    user_filenames: Sequence[str],
) -> tuple[types.FrameType | None, int, int]:
  """Returns `(frame, tb_lineno, tb_lasti)` for the deepest user traceback.

  Using `tb.tb_lineno` and `tb.tb_lasti` rather than mutable `frame.f_lineno` /
  `frame.f_lasti` preserves the exact failing line and bytecode instruction even
  after a `finally:` block (e.g. `builder.Destroy()`) has executed in the same
  frame before the exception was caught.

  Args:
    tb: Exception traceback chain to traverse.
    user_filenames: Filename tokens identifying user script frames.

  Returns:
    Tuple `(frame, tb_lineno, tb_lasti)` for the innermost matching frame.
  """
  innermost_user: tuple[types.FrameType, int, int] | None = None
  innermost_any: tuple[types.FrameType, int, int] | None = None
  cur = tb
  depth = 0
  while cur is not None and depth < 128:
    frame = cur.tb_frame
    entry = (frame, int(cur.tb_lineno or 0), int(cur.tb_lasti))
    innermost_any = entry
    if _matches_user_filename(frame.f_code.co_filename, user_filenames):
      innermost_user = entry
    cur = cur.tb_next
    depth += 1
  chosen = innermost_user if innermost_user is not None else innermost_any
  if chosen is None:
    return None, 0, -1
  return chosen


def _find_innermost_user_frame(
    tb: types.TracebackType | None,
    user_filenames: Sequence[str],
) -> types.FrameType | None:
  """Returns the deepest user frame in `tb`, falling back to innermost frame."""
  frame, _, _ = _find_innermost_user_traceback(tb, user_filenames)
  return frame


def _get_frame_source_lines(
    frame: types.FrameType,
    user_source: str,
    user_filenames: Sequence[str],
    *,
    lineno: int | None = None,
) -> tuple[str, list[str], int]:
  """Returns `(line, all_lines_window, zero_based_index_in_window)`."""
  eff_lineno = (
      int(lineno)
      if (lineno is not None and int(lineno) > 0)
      else int(frame.f_lineno or 0)
  )
  if eff_lineno <= 0:
    return "", [], 0
  if user_source and _matches_user_filename(
      frame.f_code.co_filename, user_filenames
  ):
    all_lines = user_source.splitlines()
    if 1 <= eff_lineno <= len(all_lines):
      start = max(0, eff_lineno - 7)
      end = min(len(all_lines), eff_lineno + 6)
      window = all_lines[start:end]
      idx = (eff_lineno - 1) - start
      return window[idx], window, idx
  line = linecache.getline(frame.f_code.co_filename, eff_lineno).rstrip("\r\n")
  if not line:
    return "", [], 0
  window = []
  start_ln = max(1, eff_lineno - 6)
  end_ln = eff_lineno + 6
  for ln in range(start_ln, end_ln + 1):
    txt = linecache.getline(frame.f_code.co_filename, ln).rstrip("\r\n")
    if txt or ln == eff_lineno:
      window.append(txt)
    elif ln < eff_lineno:
      window.append("")
  idx = eff_lineno - start_ln
  if 0 <= idx < len(window):
    return line, window, idx
  return line, [line], 0


def _get_frame_call_position(
    frame: types.FrameType | None,
    *,
    lasti: int | None = None,
) -> tuple[int, int, int, int] | None:
  """Returns `(lineno, end_lineno, col, end_col)` via Python 3.11+ co_positions."""
  if frame is None:
    return None
  co_positions_fn = getattr(frame.f_code, "co_positions", None)
  if co_positions_fn is None:
    return None
  try:
    eff_lasti = (
        int(lasti)
        if (lasti is not None and int(lasti) >= 0)
        else int(frame.f_lasti)
    )
    instr_idx = eff_lasti // 2
    if instr_idx < 0:
      return None
    for idx, pos in enumerate(co_positions_fn()):
      if idx == instr_idx:
        if (
            pos
            and pos[0] is not None
            and pos[1] is not None
            and pos[2] is not None
            and pos[3] is not None
        ):
          return (int(pos[0]), int(pos[1]), int(pos[2]), int(pos[3]))
        return None
  except (AttributeError, TypeError, ValueError):
    return None
  return None


def _parse_snippet_with_origin(
    snippet: str,
    snippet_start_lineno: int,
) -> tuple[ast.AST | None, int, int, int]:
  """Parses `snippet` and returns `(tree, start_ln, dedent_b, line1_extra_b)`."""
  lines = snippet.splitlines()
  first_nonblank = 0
  while first_nonblank < len(lines) and not lines[first_nonblank].strip():
    first_nonblank += 1
  if first_nonblank >= len(lines):
    return None, 0, 0, 0
  trimmed_lines = lines[first_nonblank:]
  dedented = textwrap.dedent("\n".join(trimmed_lines))
  first_line_orig = trimmed_lines[0]
  first_line_dedented = dedented.splitlines()[0] if dedented else ""
  common_dedent_bytes = max(
      0,
      len(first_line_orig.encode("utf-8"))
      - len(first_line_dedented.encode("utf-8")),
  )
  stripped = dedented.strip()
  if not stripped:
    return None, 0, 0, 0
  extra_strip = len(first_line_dedented) - len(first_line_dedented.lstrip())
  first_line_extra_bytes = (
      len(first_line_dedented[:extra_strip].encode("utf-8"))
      if extra_strip
      else 0
  )
  candidates = (stripped,)
  if stripped.endswith(":"):
    candidates = (stripped, f"{stripped}\n  pass")
  for cand in candidates:
    try:
      return (
          ast.parse(cand, mode="exec"),
          snippet_start_lineno + first_nonblank,
          common_dedent_bytes,
          first_line_extra_bytes,
      )
    except SyntaxError:
      continue
  return None, 0, 0, 0


def _try_parse_statement_with_origin(
    single_line: str,
    window: Sequence[str] = (),
    target_idx: int = 0,
    frame_lineno: int = 1,
) -> tuple[ast.AST | None, int, int, int]:
  """Parses `single_line`, expanding to surrounding lines with source origin."""
  tree, start_ln, dedent_bytes, line1_extra_bytes = _parse_snippet_with_origin(
      single_line, frame_lineno
  )
  if tree is not None or not window:
    return tree, start_ln, dedent_bytes, line1_extra_bytes
  for up in range(0, min(target_idx, 6) + 1):
    for down in range(0, min(len(window) - 1 - target_idx, 6) + 1):
      if up == 0 and down == 0:
        continue
      snippet = "\n".join(window[target_idx - up : target_idx + down + 1])
      parsed, p_start_ln, p_dedent, p_extra = _parse_snippet_with_origin(
          snippet, frame_lineno - up
      )
      if parsed is not None:
        return parsed, p_start_ln, p_dedent, p_extra
  return None, 0, 0, 0


def _try_parse_statement(
    single_line: str,
    window: Sequence[str] = (),
    target_idx: int = 0,
) -> ast.AST | None:
  """Parses `single_line`, expanding to surrounding lines for multi-line calls."""
  tree, _, _, _ = _try_parse_statement_with_origin(
      single_line, window, target_idx
  )
  return tree


def _resolve_static_expr(
    node: ast.AST,
    frame: types.FrameType | None,
    namespace: Mapping[str, Any] | None,
    *,
    reject_descriptors: bool = True,
) -> tuple[bool, Any]:
  """Resolves `ast.Name` / `ast.Attribute` strictly via `getattr_static`."""
  if isinstance(node, ast.Name):
    name = node.id
    if frame is not None:
      if name in frame.f_locals:
        return True, frame.f_locals[name]
      if name in frame.f_globals:
        return True, frame.f_globals[name]
    if namespace is not None and name in namespace:
      return True, namespace[name]
    if hasattr(builtins, name):
      return True, inspect.getattr_static(builtins, name)
    return False, None

  if isinstance(node, ast.Attribute):
    found, base_obj = _resolve_static_expr(
        node.value, frame, namespace, reject_descriptors=True
    )
    if not found:
      return False, None
    try:
      resolved = inspect.getattr_static(base_obj, node.attr)
    except AttributeError:
      return False, None
    if reject_descriptors and isinstance(resolved, _DESCRIPTOR_TYPES):
      return False, None
    return True, resolved

  return False, None


def _resolve_dotted_name_static(
    dotted: str,
    frame: types.FrameType | None,
    namespace: Mapping[str, Any] | None,
    *,
    reject_descriptors: bool = True,
) -> tuple[bool, Any]:
  """Resolves a dotted identifier string strictly via `getattr_static`."""
  parts = [p for p in dotted.split(".") if p]
  if not parts:
    return False, None
  root = parts[0]
  obj: Any = None
  found = False
  if frame is not None:
    if root in frame.f_locals:
      obj = frame.f_locals[root]
      found = True
    elif root in frame.f_globals:
      obj = frame.f_globals[root]
      found = True
  if not found and namespace is not None and root in namespace:
    obj = namespace[root]
    found = True
  if not found and hasattr(builtins, root):
    obj = inspect.getattr_static(builtins, root)
    found = True
  if not found:
    return False, None
  for idx, attr in enumerate(parts[1:]):
    try:
      obj = inspect.getattr_static(obj, attr)
    except AttributeError:
      return False, None
    is_intermediate = idx < len(parts) - 2
    if (is_intermediate or reject_descriptors) and isinstance(
        obj, _DESCRIPTOR_TYPES
    ):
      return False, None
  return True, obj


def _collect_safe_attr_names(
    receiver: Any,
    *,
    deadline: float,
    allow_com_typeinfo: bool = False,
) -> tuple[list[str], bool]:
  """Collects attribute names without firing `@property` getters."""
  names: list[str] = []
  seen: set[str] = set()
  truncated = False

  def _add_all(iterable: Sequence[str] | Any) -> None:
    nonlocal truncated
    for item in iterable:
      if time.monotonic() > deadline:
        truncated = True
        return
      if isinstance(item, str) and item not in seen:
        seen.add(item)
        names.append(item)

  # 1. For modules and classes, inspect __dict__ and dir(type/cls) safely.
  if isinstance(receiver, types.ModuleType):
    try:
      mod_dict = object.__getattribute__(receiver, "__dict__")
      if isinstance(mod_dict, Mapping):
        _add_all(list(mod_dict.keys()))
    except (AttributeError, TypeError):
      pass
    return names, truncated

  if isinstance(receiver, type):
    try:
      _add_all(dir(receiver))
    except BaseException:  # pylint: disable=broad-exception-caught
      pass
    return names, truncated

  # 1.5. For COM dispatch wrappers (CDispatch / gen_py), inspect static
  #      `_prop_map_*` / `_olerepr_` metadata (and live `ITypeInfo` only when
  #      explicitly allowed on a COM STA thread) without falling through to
  #      `dir(type(receiver))` wrapper dict helpers (`get`, `items`, `values`).
  if _has_com_dispatch_surface(receiver):
    _, com_names, _, com_trunc = _inspect_com_typeinfo_readonly(
        receiver, deadline=deadline, allow_live_ole=allow_com_typeinfo
    )
    return com_names, com_trunc

  # 2. For instances, inspect dir(type(receiver)) + raw instance __dict__ keys.
  # Never call getattr() or inspect.getmembers(), so @property getters cannot
  # execute.
  try:
    _add_all(dir(type(receiver)))
  except BaseException:  # pylint: disable=broad-exception-caught
    pass
  if truncated:
    return names, True

  try:
    inst_dict = object.__getattribute__(receiver, "__dict__")
    if isinstance(inst_dict, Mapping):
      _add_all(list(inst_dict.keys()))
  except (AttributeError, TypeError):
    pass

  return names, truncated


def _unwrap_static_descriptor(attr: Any) -> Any:
  """Unwraps staticmethod/classmethod descriptors without invoking getters."""
  if isinstance(attr, (staticmethod, classmethod)):
    return attr.__func__
  return attr


def _extract_doc_signatures(
    doc: str | None,
    symbol_name: str,
    *,
    max_signatures: int,
    allow_init: bool = False,
) -> list[str]:
  """Extracts pybind11 / C-extension overload headers from `__doc__`."""
  if not isinstance(doc, str) or not doc.strip():
    return []
  concrete_sigs: list[str] = []
  generic_sigs: list[str] = []
  sym_low = symbol_name.lower()
  for raw_line in doc.splitlines()[:32]:
    line = raw_line.strip()
    if not line or line.lower().startswith("overloaded function"):
      continue
    match = _DOC_OVERLOAD_LINE_RE.match(line)
    if not match:
      if concrete_sigs:
        break
      continue
    sig_text = match.group(1).strip()
    sig_low = sig_text.lower()
    sig_head = sig_low.split("(", 1)[0].strip()
    sig_leaf = sig_head.rsplit(".", 1)[-1]
    if sym_low and sig_leaf != sym_low:
      if not (allow_init and sig_leaf == "__init__"):
        continue
    sig_text = sig_text[:MAX_SINGLE_SIG_CHARS]
    if "(*args, **kwargs)" in sig_text or "(*args)" in sig_text:
      generic_sigs.append(sig_text)
    else:
      concrete_sigs.append(sig_text)

  chosen = concrete_sigs if concrete_sigs else generic_sigs
  result: list[str] = []
  total_chars = 0
  for sig_text in chosen:
    if total_chars + len(sig_text) > MAX_DOC_SIG_CHARS and result:
      break
    result.append(sig_text)
    total_chars += len(sig_text)
    if len(result) >= max_signatures:
      break
  return result


def _extract_pybind_exc_signatures(
    exc_msg: str,
    symbol_name: str,
    *,
    max_signatures: int,
) -> tuple[list[str], str]:
  """Extracts pybind11 overload signatures from a TypeError message body."""
  if (
      not isinstance(exc_msg, str)
      or max_signatures <= 0
      or "supported:" not in exc_msg.lower()
  ):
    return [], ""
  idx = exc_msg.lower().find("supported:")
  body = exc_msg[idx + len("supported:") : idx + 2048]
  invoked_idx = body.lower().find("invoked with:")
  if invoked_idx >= 0:
    body = body[:invoked_idx]
  sigs = _extract_doc_signatures(
      body,
      symbol_name,
      max_signatures=max_signatures,
      allow_init=True,
  )
  if not sigs and symbol_name:
    sigs = _extract_doc_signatures(
        body,
        "",
        max_signatures=max_signatures,
        allow_init=True,
    )
  if not sigs:
    header_sym = ""
    head_m = _TYPE_ERROR_CALLABLE_RE.search(exc_msg[:idx])
    if head_m:
      leaf = head_m.group(1).strip().rsplit(".", 1)[-1]
      if leaf and leaf not in ("__init__", "__new__"):
        header_sym = leaf
    prefix = symbol_name or header_sym
    total_chars = 0
    for raw_line in body.splitlines()[:32]:
      line = raw_line.strip()
      if not line:
        if sigs:
          break
        continue
      if line.lower().startswith("invoked with:"):
        break
      match = _PYBIND_NAMELESS_OVERLOAD_RE.match(line)
      if not match:
        if sigs:
          break
        continue
      sig_part = match.group(1).strip()
      if ")" not in sig_part:
        continue
      sig_text = (f"{prefix}{sig_part}" if prefix else sig_part)[
          :MAX_SINGLE_SIG_CHARS
      ]
      if total_chars + len(sig_text) > MAX_DOC_SIG_CHARS and sigs:
        break
      sigs.append(sig_text)
      total_chars += len(sig_text)
      if len(sigs) >= max_signatures:
        break
  inferred_sym = ""
  if sigs:
    head = sigs[0].split("(", 1)[0].strip()
    leaf = head.rsplit(".", 1)[-1]
    if leaf and leaf not in ("__init__", "__new__"):
      inferred_sym = leaf
  return sigs, inferred_sym


def _is_safe_for_inspect_signature(target: Any) -> bool:
  """Returns False for COM proxies or custom-`__getattr__` callable objects."""
  if _get_ole_dispatch_readonly(target) is not None:
    return False
  if isinstance(target, _DIRECT_CALLABLE_TYPES):
    return True
  try:
    if inspect.getattr_static(type(target), "__getattr__", None) is not None:
      return False
  except AttributeError:
    pass
  return True


_SAFE_DOC_TYPES = _DIRECT_CALLABLE_TYPES + (
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
    types.ClassMethodDescriptorType,
)


def _safe_read_doc(target: Any) -> str | None:
  """Reads `__doc__` from a callable/type without firing user `@property`."""
  static_doc = inspect.getattr_static(target, "__doc__", None)
  if isinstance(static_doc, str):
    return static_doc
  if isinstance(target, _SAFE_DOC_TYPES) or (
      callable(target)
      and not isinstance(target, _DESCRIPTOR_TYPES)
      and _is_safe_for_inspect_signature(target)
  ):
    raw_doc = getattr(target, "__doc__", None)
    if isinstance(raw_doc, str):
      return raw_doc
  return None


def _is_generic_star_args_sig(sig_text: str) -> bool:
  """Returns True if `sig_text` is a generic `(*args, ...)` wrapper header."""
  return bool(_GENERIC_STAR_ARGS_RE.search(sig_text))


def _extract_doc_sigs_with_init_fallback(
    target: Any,
    symbol_name: str,
    *,
    max_signatures: int,
) -> list[str]:
  """Extracts `__doc__` overloads, falling back to `__init__.__doc__`."""
  doc = _safe_read_doc(target)
  doc_sigs = _extract_doc_signatures(
      doc,
      symbol_name,
      max_signatures=max_signatures,
  )
  has_concrete = any(not _is_generic_star_args_sig(s) for s in doc_sigs)
  if not has_concrete and isinstance(target, type):
    init_fn = inspect.getattr_static(target, "__init__", None)
    if init_fn is not None:
      init_doc = _safe_read_doc(init_fn)
      init_sigs = _extract_doc_signatures(
          init_doc,
          symbol_name,
          max_signatures=max_signatures,
          allow_init=True,
      )
      if init_sigs:
        return init_sigs
  return doc_sigs


def _extract_callable_signatures(
    raw_callable: Any,
    symbol_name: str,
    *,
    max_signatures: int,
) -> list[str]:
  """Extracts signature(s) for `raw_callable` without invoking properties."""
  if isinstance(raw_callable, _DESCRIPTOR_TYPES):
    return []
  target = _unwrap_static_descriptor(raw_callable)
  if not _is_safe_for_inspect_signature(target):
    return []
  if not callable(target):
    return []
  try:
    sig = inspect.signature(target)
    sig_str = str(sig)
    formatted = f"{symbol_name}{sig_str}"
    sig_params = sig_str.split("->", 1)[0].strip()
    if _is_generic_star_args_sig(sig_params):
      doc_sigs = _extract_doc_sigs_with_init_fallback(
          target,
          symbol_name,
          max_signatures=max_signatures,
      )
      if doc_sigs:
        return doc_sigs
    return [formatted[:MAX_SINGLE_SIG_CHARS]]
  except (ValueError, TypeError):
    return _extract_doc_sigs_with_init_fallback(
        target,
        symbol_name,
        max_signatures=max_signatures,
    )


def _describe_object_type(obj: Any) -> str:
  """Returns a readable type/module name for diagnostics without descriptor eval."""
  if isinstance(obj, types.ModuleType):
    return str(getattr(obj, "__name__", "module") or "module")
  if isinstance(obj, type):
    return str(getattr(obj, "__name__", "") or type(obj).__name__)
  return str(type(obj).__name__)


def _extract_missing_attr_name(exc: AttributeError) -> tuple[str, bool]:
  """Returns `(attr_name, is_readonly_or_prop_set)` for Python/COM AttributeError."""
  msg = str(exc).strip()
  prop_set_match = _COM_PROP_SET_ERROR_RE.match(msg)
  readonly_name = ""
  for ro_re in _READONLY_ATTR_ERROR_RES:
    ro_match = ro_re.search(msg)
    if ro_match:
      readonly_name = ro_match.group(1)
      break
  native_name = str(getattr(exc, "name", "") or "")
  if native_name:
    return native_name, bool(prop_set_match or readonly_name)
  if prop_set_match:
    return prop_set_match.group(2), True
  if readonly_name:
    return readonly_name, True
  attr_match = _ATTR_ERROR_RE.search(msg)
  if attr_match:
    return attr_match.group(1), False
  com_attr_match = _COM_ATTR_ERROR_RE.match(msg)
  if com_attr_match:
    return com_attr_match.group(1), False
  return "", False


def _find_com_dispatch_frame_target(
    tb: types.TracebackType | None,
) -> tuple[Any, bool, str]:
  """Recovers COM `self` and `attr` from innermost `__getattr__`/`__setattr__`."""
  found_obj: Any = None
  found = False
  found_attr = ""
  cur = tb
  depth = 0
  while cur is not None and depth < 128:
    frame = cur.tb_frame
    if frame.f_code.co_name in ("__getattr__", "__setattr__"):
      self_obj = frame.f_locals.get("self")
      if self_obj is not None and _has_com_dispatch_surface(self_obj):
        found_obj = self_obj
        found = True
        raw_attr = frame.f_locals.get("attr")
        if not isinstance(raw_attr, str) or not raw_attr:
          raw_attr = frame.f_locals.get("name")
        found_attr = str(raw_attr) if isinstance(raw_attr, str) else ""
    cur = cur.tb_next
    depth += 1
  return found_obj, found, found_attr


def _extract_attr_error_target(
    exc: AttributeError,
    frame: types.FrameType | None,
    source_line: str,
    source_window: Sequence[str],
    source_idx: int,
    namespace: Mapping[str, Any] | None,
) -> tuple[Any, bool, str]:
  """Returns `(receiver, has_receiver, missing_attr)` for an AttributeError."""
  missing_attr, _ = _extract_missing_attr_name(exc)

  # Python 3.10+ sets exc.obj and exc.name when raised by native attribute
  # lookup (including None.foo). Manually raised AttributeError("...") has
  # exc.obj == None and exc.name == None, so fall through to COM frame / AST.
  exc_obj = getattr(exc, "obj", _MISSING)
  if exc_obj is not _MISSING and (
      exc_obj is not None or getattr(exc, "name", None) is not None
  ):
    return exc_obj, True, missing_attr

  # Fallback 1: innermost win32com CDispatch / DispatchBaseClass __getattr__ or
  # __setattr__ frame (handles chained expressions like feats.Item(0).Name).
  com_obj, has_com_obj, com_attr = _find_com_dispatch_frame_target(
      exc.__traceback__
  )
  if has_com_obj:
    return com_obj, True, missing_attr or com_attr

  # Fallback 2: resolve receiver from AST of failing source line / statement.
  # When `missing_attr` is unknown (e.g. generic C-extension AttributeError),
  # never walk an expanded multi-line statement window (which can include
  # unrelated `finally:` cleanup calls); only inspect an assignment target on
  # the exact failing `source_line`.
  if missing_attr:
    tree = _try_parse_statement(source_line, source_window, source_idx)
    if tree is not None:
      for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == missing_attr:
          found, recv = _resolve_static_expr(
              node.value, frame, namespace, reject_descriptors=True
          )
          if found:
            return recv, True, missing_attr
  elif source_line.strip():
    try:
      line_tree = ast.parse(source_line.strip())
    except SyntaxError:
      line_tree = None
    if line_tree is not None and line_tree.body:
      stmt = line_tree.body[0]
      assign_targets: list[ast.expr] = []
      if isinstance(stmt, ast.Assign):
        assign_targets = list(stmt.targets)
      elif isinstance(stmt, ast.AugAssign):
        assign_targets = [stmt.target]
      for tgt in assign_targets:
        if isinstance(tgt, ast.Attribute):
          found, recv = _resolve_static_expr(
              tgt.value, frame, namespace, reject_descriptors=True
          )
          if found:
            return recv, True, tgt.attr

  if source_line and missing_attr:
    suffix = f".{missing_attr}"
    for match in _LINE_ATTR_CHAIN_RE.finditer(source_line):
      chain = match.group(1)
      if chain.endswith(suffix):
        prefix = chain[: -len(suffix)]
        found, recv = _resolve_dotted_name_static(
            prefix, frame, namespace, reject_descriptors=True
        )
        if found:
          return recv, True, missing_attr

  return None, False, missing_attr


def _extract_type_error_callable(
    exc: TypeError,
    frame: types.FrameType | None,
    source_line: str,
    source_window: Sequence[str],
    source_idx: int,
    namespace: Mapping[str, Any] | None,
    *,
    frame_lineno: int | None = None,
    frame_lasti: int | None = None,
) -> tuple[Any, str, str]:
  """Returns `(callable_obj, target_type, target_symbol)` for a TypeError."""
  msg = str(exc)[:512]
  full_hint = ""
  hint_leaf = ""
  prefer_type_call = False
  match = _TYPE_ERROR_CALLABLE_RE.search(msg)
  if match:
    full_hint = match.group(1)
    hint_leaf = full_hint.split(".")[-1]
    if hint_leaf in ("__init__", "__new__"):
      if "." in full_hint:
        full_hint = full_hint.rsplit(".", 1)[0]
        hint_leaf = full_hint.split(".")[-1]
      else:
        full_hint = ""
        hint_leaf = ""
        prefer_type_call = True
  elif not _TYPE_ERROR_CALL_ARG_RE.search(msg):
    # Not a call/argument TypeError (e.g. operator/subscript/iteration error).
    return None, "", ""

  eff_lineno = (
      int(frame_lineno)
      if (frame_lineno is not None and int(frame_lineno) > 0)
      else (frame.f_lineno if frame is not None and frame.f_lineno > 0 else 1)
  )
  tree, start_ln, dedent_bytes, line1_extra_bytes = (
      _try_parse_statement_with_origin(
          source_line, source_window, source_idx, eff_lineno
      )
  )
  call_pos = (
      _get_frame_call_position(frame, lasti=frame_lasti)
      if tree is not None
      else None
  )
  total_ast_calls = 0
  unambiguous_calls: list[tuple[Any, str, str]] = []
  hint_match_candidate: tuple[Any, str, str] | None = None
  pos_exact_found = False
  pos_exact_candidate: tuple[Any, str, str] | None = None
  pos_tight_match: tuple[int, int, tuple[Any, str, str] | None] | None = None

  if tree is not None:
    for node in ast.walk(tree):
      if not isinstance(node, ast.Call):
        continue
      total_ast_calls += 1
      func_node = node.func
      candidate: tuple[Any, str, str] | None = None
      if isinstance(func_node, ast.Attribute):
        sym = func_node.attr
        found_recv, recv = _resolve_static_expr(
            func_node.value, frame, namespace, reject_descriptors=True
        )
        if found_recv:
          try:
            fn_obj = inspect.getattr_static(recv, sym)
          except AttributeError:
            fn_obj = _MISSING
          if fn_obj is not _MISSING:
            recv_type = (
                recv.__name__ if isinstance(recv, type) else type(recv).__name__
            )
            candidate = (fn_obj, recv_type, sym)
      elif isinstance(func_node, ast.Name):
        sym = func_node.id
        found_fn, fn_obj = _resolve_static_expr(
            func_node, frame, namespace, reject_descriptors=True
        )
        if found_fn:
          candidate = (fn_obj, "", sym)

      if candidate is not None:
        unambiguous_calls.append(candidate)
        if (
            hint_leaf
            and candidate[2] == hint_leaf
            and hint_match_candidate is None
        ):
          hint_match_candidate = candidate

      if call_pos is not None and node.end_col_offset is not None:
        end_line_rel = node.end_lineno or node.lineno
        abs_ln = start_ln + node.lineno - 1
        abs_end_ln = start_ln + end_line_rel - 1
        abs_col = (
            node.col_offset
            + dedent_bytes
            + (line1_extra_bytes if node.lineno == 1 else 0)
        )
        abs_end_col = (
            node.end_col_offset
            + dedent_bytes
            + (line1_extra_bytes if end_line_rel == 1 else 0)
        )
        if (abs_ln, abs_end_ln, abs_col, abs_end_col) == call_pos:
          pos_exact_found = True
          pos_exact_candidate = candidate
        elif (
            abs_end_ln == call_pos[1]
            and abs_end_col == call_pos[3]
            and (abs_ln, abs_col) <= (call_pos[0], call_pos[2])
        ):
          if pos_tight_match is None or (abs_ln, abs_col) > (
              pos_tight_match[0],
              pos_tight_match[1],
          ):
            pos_tight_match = (abs_ln, abs_col, candidate)

  # Prefer exact Python 3.11+ instruction column span when available so
  # multi-call lines like CreatePlane(Point3d(0,0,0), Vector3d(*u), 1)
  # pinpoint the exact failing call without misattributing chained calls.
  if pos_exact_found:
    if pos_exact_candidate is not None and (
        not hint_leaf or pos_exact_candidate[2] == hint_leaf
    ):
      return pos_exact_candidate
    if not full_hint:
      return None, "", ""
  elif pos_tight_match is not None:
    if pos_tight_match[2] is not None and (
        not hint_leaf or pos_tight_match[2][2] == hint_leaf
    ):
      return pos_tight_match[2]
    if not full_hint:
      return None, "", ""

  if hint_match_candidate is not None:
    return hint_match_candidate

  # Only use fallback AST call when there is no conflicting hint name and
  # exactly one call exists on the failing statement (or one type call for
  # pybind11 __init__ errors on Python 3.10 without co_positions).
  if not hint_leaf:
    if total_ast_calls == 1 and len(unambiguous_calls) == 1:
      return unambiguous_calls[0]
    if prefer_type_call:
      type_calls = [c for c in unambiguous_calls if isinstance(c[0], type)]
      if len(type_calls) == 1:
        return type_calls[0]

  if full_hint:
    # Preserve dotted qualname (e.g. "Part.extrude") so we never collide with
    # a bare top-level function when `user_source` is empty.
    found_fn, fn_obj = _resolve_dotted_name_static(
        full_hint, frame, namespace, reject_descriptors=False
    )
    if found_fn:
      target_type = full_hint.rsplit(".", 1)[0] if "." in full_hint else ""
      return fn_obj, target_type, hint_leaf

  return None, "", hint_leaf


def _first_safe_doc_line(target: Any) -> str:
  """Returns the first concise doc line from a descriptor or callable safely."""
  raw_doc: Any = None
  if isinstance(target, _DESCRIPTOR_TYPES):
    raw_doc = getattr(target, "__doc__", None)
  else:
    raw_doc = _safe_read_doc(target)
  if not isinstance(raw_doc, str) or not raw_doc.strip():
    return ""
  for raw_line in raw_doc.splitlines():
    cleaned = " ".join(raw_line.split())
    if cleaned:
      return cleaned[:MAX_SINGLE_SIG_CHARS]
  return ""


def _extract_null_chain_parent(
    frame: types.FrameType | None,
    source_line: str,
    source_window: Sequence[str],
    source_idx: int,
    namespace: Mapping[str, Any] | None,
    missing_attr: str,
) -> tuple[Any, bool, str]:
  """Resolves `(parent_obj, found, null_prop)` for `parent.null_prop.leaf`."""
  tree = _try_parse_statement(source_line, source_window, source_idx)
  if tree is not None:
    for node in ast.walk(tree):
      if (
          isinstance(node, ast.Attribute)
          and (not missing_attr or node.attr == missing_attr)
          and isinstance(node.value, ast.Attribute)
      ):
        found, parent_obj = _resolve_static_expr(
            node.value.value, frame, namespace, reject_descriptors=True
        )
        if found and parent_obj is not None:
          return parent_obj, True, node.value.attr

  if source_line and missing_attr:
    suffix = f".{missing_attr}"
    for match in _LINE_ATTR_CHAIN_RE.finditer(source_line):
      chain = match.group(1)
      if chain.endswith(suffix):
        parts = chain.split(".")
        if len(parts) >= 3:
          parent_chain = ".".join(parts[:-2])
          null_prop = parts[-2]
          found, parent_obj = _resolve_dotted_name_static(
              parent_chain, frame, namespace, reject_descriptors=True
          )
          if found and parent_obj is not None:
            return parent_obj, True, null_prop

  return None, False, ""


def _find_chained_child_attr(
    source_line: str,
    source_window: Sequence[str],
    source_idx: int,
    missing_attr: str,
) -> str:
  """Returns `child` when source accesses `recv.<missing_attr>.<child>`."""
  if not missing_attr:
    return ""
  tree = _try_parse_statement(source_line, source_window, source_idx)
  if tree is not None:
    for node in ast.walk(tree):
      if (
          isinstance(node, ast.Attribute)
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == missing_attr
      ):
        return node.attr
  return ""


def _split_identifier_words_ordered(name: str) -> list[str]:
  """Splits CamelCase or snake_case identifier into ordered alpha words (>=3)."""
  words: list[str] = []
  for seg in name.split("_"):
    for word in _CAMEL_WORD_RE.findall(seg):
      low = word.lower()
      if len(low) >= 3 and low.isalpha():
        words.append(low)
  return words


def _split_identifier_words(name: str) -> set[str]:
  """Splits CamelCase or snake_case identifier into lowercase words (>=3)."""
  words: set[str] = set()
  for seg in name.split("_"):
    for word in _CAMEL_WORD_RE.findall(seg):
      low = word.lower()
      if len(low) >= 3:
        words.add(low)
  return words


def _fallback_member_suggestions(
    receiver: Any,
    target_symbol: str,
    cand_names: Sequence[str],
    *,
    child_attr: str = "",
    max_matches: int,
    deadline: float,
) -> tuple[list[str], bool]:
  """Provides read-only fallback members when fuzzy matching returns empty."""
  limit = max(0, min(int(max_matches), MAX_CLOSEST_MATCHES))
  if limit == 0 or not cand_names or receiver is None:
    return [], False
  if time.monotonic() > deadline:
    return [], True

  include_private = target_symbol.startswith("_")
  public_cands = [
      c
      for c in cand_names
      if isinstance(c, str)
      and c
      and c != target_symbol
      and (include_private or not c.startswith("_"))
  ]
  if not public_cands:
    return [], False

  selected: list[str] = []
  selected_set: set[str] = set()
  truncated = False

  def _add(name: str) -> None:
    if name not in selected_set and len(selected) < limit:
      selected_set.add(name)
      selected.append(name)

  # 1. For chained access `recv.<missing>.<child>`, locate nested type/enum
  #    containers on `recv` that define `<child>` (strictly read-only).
  nested_types: list[str] = []
  child_low = child_attr.lower()
  if isinstance(receiver, type) or child_attr:
    for idx, cand in enumerate(public_cands[:256]):
      if (idx & 31) == 0 and time.monotonic() > deadline:
        truncated = True
        break
      try:
        static_val = inspect.getattr_static(receiver, cand)
      except AttributeError:
        continue
      if isinstance(static_val, type):
        nested_types.append(cand)
        if child_attr:
          try:
            nested_names = dir(static_val)
          except BaseException:  # pylint: disable=broad-exception-caught
            nested_names = ()
          if any(
              n == child_attr or n.lower() == child_low for n in nested_names
          ):
            _add(cand)

  # 2. Prefer members sharing any CamelCase/snake_case sub-word with target.
  target_words = _split_identifier_words(target_symbol)
  if target_words and len(selected) < limit and time.monotonic() <= deadline:
    word_hits: list[tuple[int, str]] = []
    for cand in public_cands:
      overlap = len(target_words & _split_identifier_words(cand))
      if overlap:
        word_hits.append((overlap, cand))
    word_hits.sort(key=lambda item: (-item[0], item[1]))
    for _, cand in word_hits:
      _add(cand)

  # 3. Prefer nested type/enum members when the missing symbol looks like a
  #    type or enum name (starts with uppercase).
  if target_symbol[:1].isupper() and len(selected) < limit:
    for cand in sorted(nested_types):
      _add(cand)

  # 4. Bounded alphabetical sample of remaining public members so the caller
  #    sees actual API surface without spending an extra dir() round-trip.
  if len(selected) < limit:
    for cand in sorted(public_cands):
      _add(cand)

  return selected[:limit], truncated


def _is_attr_store_instruction(
    frame: types.FrameType | None, *, lasti: int | None = None
) -> bool:
  """Returns True if `frame` failed on a `STORE_ATTR` bytecode instruction."""
  if frame is None:
    return False
  try:
    eff_lasti = (
        int(lasti)
        if (lasti is not None and int(lasti) >= 0)
        else int(frame.f_lasti)
    )
    co_code = frame.f_code.co_code
    if 0 <= eff_lasti < len(co_code):
      return dis.opname[co_code[eff_lasti]].startswith("STORE_ATTR")
  except (AttributeError, IndexError, TypeError, ValueError):
    return False
  return False


def _extract_type_error_attr_assign(
    frame: types.FrameType | None,
    source_line: str,
    source_window: Sequence[str],
    source_idx: int,
    namespace: Mapping[str, Any] | None,
) -> tuple[Any, Any, str, str]:
  """Returns `(recv, descriptor, target_type, attr)` for `recv.attr = val`."""
  tree = _try_parse_statement(source_line, source_window, source_idx)
  if tree is None:
    return None, None, "", ""
  for node in ast.walk(tree):
    if not isinstance(node, ast.Assign):
      continue
    for target in node.targets:
      if not isinstance(target, ast.Attribute):
        continue
      found, recv = _resolve_static_expr(
          target.value, frame, namespace, reject_descriptors=True
      )
      if not found or recv is None:
        continue
      recv_type = (
          recv.__name__ if isinstance(recv, type) else type(recv).__name__
      )
      owner = recv if isinstance(recv, type) else type(recv)
      try:
        desc = inspect.getattr_static(owner, target.attr)
      except AttributeError:
        try:
          desc = inspect.getattr_static(recv, target.attr)
        except AttributeError:
          desc = None
      return recv, desc, recv_type, target.attr
  return None, None, "", ""


def introspect_python_exception(
    exc: BaseException,
    *,
    engine: str = "python",
    version: str = "",
    namespace: Mapping[str, Any] | None = None,
    user_source: str = "",
    user_filenames: Sequence[str] = DEFAULT_USER_FILENAMES,
    budget_s: float = DEFAULT_BUDGET_S,
    max_matches: int = MAX_CLOSEST_MATCHES,
    max_signatures: int = MAX_SIGNATURES,
    max_bytes: int = MAX_PAYLOAD_BYTES,
    allow_com_typeinfo: bool = False,
) -> dict[str, Any] | None:
  """Introspects a Python `AttributeError`, `NameError`, or `TypeError`.

  Strictly read-only (`inspect.getattr_static` only; never invokes `@property`
  getters or user callables) and fail-open. Live COM `_oleobj_.GetTypeInfo`
  calls are disabled by default (`allow_com_typeinfo=False`) so off-STA callers
  never execute cross-thread COM RPCs; static `_prop_map_*`/`_olerepr_`
  metadata is still inspected safely in-process.

  Args:
    exc: The raised exception instance.
    engine: CAD engine / suite name (e.g. "build123d", "cadquery", "nx").
    version: Optional engine version string.
    namespace: Optional execution namespace mapping.
    user_source: Optional user script source string for line lookup.
    user_filenames: Filename patterns identifying user code frames.
    budget_s: Maximum wall-clock seconds allowed (clamped `< 0.2s`).
    max_matches: Maximum closest matches to return (`<= 8`).
    max_signatures: Maximum signatures to return (`<= 4`).
    max_bytes: Maximum serialized JSON payload bytes (`<= 1536`).
    allow_com_typeinfo: If True, allows read-only COM `ITypeInfo` calls on
      `_oleobj_` (safe only on a COM STA thread; default False).

  Returns:
    A bounded JSON-serializable dict, or `None` if `exc` is not an eligible
    exception type, no useful target was found, or any error occurred.
  """
  # Fail-open top-level guard: introspection must never mask the real exception.
  try:
    if not isinstance(exc, (AttributeError, NameError, TypeError)):
      return None

    start_ts, deadline = _deadline_from_budget(budget_s)
    sig_limit = max(0, min(int(max_signatures), MAX_SIGNATURES))
    frame, tb_lineno, tb_lasti = _find_innermost_user_traceback(
        exc.__traceback__, user_filenames
    )
    if frame is not None:
      source_line, source_window, source_idx = _get_frame_source_lines(
          frame, user_source, user_filenames, lineno=tb_lineno
      )
    else:
      source_line, source_window, source_idx = "", [], 0

    error_kind = ""
    target_type: str = ""
    target_symbol = ""
    closest_matches: list[str] = []
    signatures: list[str] = []
    truncated = False

    if isinstance(exc, AttributeError):
      error_kind = "missing_attr"
      receiver, has_receiver, target_symbol = _extract_attr_error_target(
          exc, frame, source_line, source_window, source_idx, namespace
      )
      exc_lower = str(exc).lower()
      is_none_receiver = (has_receiver and receiver is None) or (
          not has_receiver and "'nonetype' object has no attribute" in exc_lower
      )
      is_descriptor_receiver = (not is_none_receiver) and (
          (has_receiver and isinstance(receiver, _CHAIN_DESCRIPTOR_TYPES))
          or (
              not has_receiver
              and any(tok in exc_lower for tok in _DESCRIPTOR_ATTR_ERROR_TOKENS)
          )
      )
      if (is_none_receiver or is_descriptor_receiver) and target_symbol:
        parent_obj, has_parent, chain_prop = _extract_null_chain_parent(
            frame,
            source_line,
            source_window,
            source_idx,
            namespace,
            target_symbol,
        )
        if has_parent and parent_obj is not None:
          error_kind = (
              "null_attr_chain" if is_none_receiver else "descriptor_attr_chain"
          )
          receiver = parent_obj
          has_receiver = True
          target_type = _describe_object_type(parent_obj)
          cand_names, collect_trunc = _collect_safe_attr_names(
              parent_obj,
              deadline=deadline,
              allow_com_typeinfo=allow_com_typeinfo,
          )
          truncated = truncated or collect_trunc
          closest_matches, rank_trunc = _rank_candidates(
              chain_prop,
              cand_names,
              max_matches=max_matches,
              deadline=deadline,
          )
          truncated = truncated or rank_trunc
          if not closest_matches:
            closest_matches, fb_trunc = _fallback_member_suggestions(
                parent_obj,
                chain_prop,
                cand_names,
                max_matches=max_matches,
                deadline=deadline,
            )
            truncated = truncated or fb_trunc
          owner = (
              parent_obj if isinstance(parent_obj, type) else type(parent_obj)
          )
          try:
            prop_desc = inspect.getattr_static(owner, chain_prop)
          except AttributeError:
            prop_desc = None
          prop_doc = ""
          if prop_desc is not None and isinstance(prop_desc, _DESCRIPTOR_TYPES):
            prop_doc = _first_safe_doc_line(prop_desc)
          if prop_doc:
            chain_state = (
                "is None"
                if is_none_receiver
                else "is a class descriptor (not a nested enum/type)"
            )
            signatures.append(
                f"{chain_prop} {chain_state}: {prop_doc}"[:MAX_SINGLE_SIG_CHARS]
            )
          else:
            if is_none_receiver:
              chain_state = f"evaluated to None before .{target_symbol}"
            else:
              chain_state = (
                  "is a descriptor (not a nested enum/type) before"
                  f" .{target_symbol}"
              )
            signatures.append(
                f"{target_type}.{chain_prop} {chain_state}"[
                    :MAX_SINGLE_SIG_CHARS
                ]
            )
          target_symbol = f"{chain_prop}.{target_symbol}"
      if error_kind == "missing_attr":
        if not has_receiver or not target_symbol:
          return None
        _, is_readonly_attr = _extract_missing_attr_name(exc)
        com_names: list[str] = []
        com_sigs_by_name: dict[str, list[str]] = {}
        is_com_surface = _has_com_dispatch_surface(receiver)
        if is_com_surface:
          com_iface, com_names, com_sigs_by_name, com_trunc = (
              _inspect_com_typeinfo_readonly(
                  receiver,
                  deadline=deadline,
                  allow_live_ole=allow_com_typeinfo,
              )
          )
          truncated = truncated or com_trunc
          target_type = com_iface or _describe_object_type(receiver)
          cand_names = com_names
          if is_readonly_attr:
            error_kind = "com_property_cannot_be_set"
        else:
          target_type = _describe_object_type(receiver)
          cand_names, collect_trunc = _collect_safe_attr_names(
              receiver, deadline=deadline
          )
          truncated = truncated or collect_trunc
          if is_readonly_attr:
            error_kind = "readonly_attribute"
        closest_matches, rank_trunc = _rank_candidates(
            target_symbol,
            cand_names,
            max_matches=max_matches,
            deadline=deadline,
        )
        truncated = truncated or rank_trunc
        if is_readonly_attr and cand_names:
          setter_cands = [
              name
              for name in (
                  f"Set{target_symbol}",
                  f"set_{target_symbol}",
                  f"set{target_symbol}",
              )
              if name in cand_names
          ]
          if setter_cands:
            merged = list(dict.fromkeys(setter_cands + list(closest_matches)))
            closest_matches = merged[: max(1, int(max_matches))]
        if com_names:
          closest_matches = _pad_com_member_suggestions(
              target_symbol,
              com_names,
              closest_matches,
              max_matches=max_matches,
          )
        elif (
            not closest_matches and not is_com_surface and receiver is not None
        ):
          child_attr = _find_chained_child_attr(
              source_line, source_window, source_idx, target_symbol
          )
          closest_matches, fb_trunc = _fallback_member_suggestions(
              receiver,
              target_symbol,
              cand_names,
              child_attr=child_attr,
              max_matches=max_matches,
              deadline=deadline,
          )
          truncated = truncated or fb_trunc
        sig_seen: set[str] = set()
        for match_name in closest_matches:
          if len(signatures) >= sig_limit or time.monotonic() > deadline:
            if time.monotonic() > deadline:
              truncated = True
            break
          if com_sigs_by_name:
            for sig_str in com_sigs_by_name.get(match_name, ()):
              if sig_str not in sig_seen and len(signatures) < sig_limit:
                sig_seen.add(sig_str)
                signatures.append(sig_str)
            continue
          try:
            static_attr = inspect.getattr_static(receiver, match_name)
          except AttributeError:
            continue
          for sig_str in _extract_callable_signatures(
              static_attr,
              match_name,
              max_signatures=sig_limit - len(signatures),
          ):
            if sig_str not in sig_seen:
              sig_seen.add(sig_str)
              signatures.append(sig_str)
            if len(signatures) >= sig_limit:
              break

    elif isinstance(exc, NameError):
      error_kind = "missing_name"
      target_symbol = str(getattr(exc, "name", "") or "")
      if not target_symbol:
        match = _NAME_ERROR_RE.search(str(exc))
        if match:
          target_symbol = match.group(1)
      if not target_symbol:
        return None
      cand_names = []
      if frame is not None:
        cand_names.extend(str(k) for k in frame.f_locals.keys())
        cand_names.extend(str(k) for k in frame.f_globals.keys())
      if namespace is not None:
        cand_names.extend(str(k) for k in namespace.keys())
      cand_names.extend(dir(builtins))
      closest_matches, rank_trunc = _rank_candidates(
          target_symbol,
          cand_names,
          max_matches=max_matches,
          deadline=deadline,
      )
      truncated = truncated or rank_trunc

    elif isinstance(exc, TypeError):
      exc_msg = str(exc)[:512]
      handled_setter = False
      if (
          _TYPE_ERROR_SETTER_TYPE_RE.search(exc_msg)
          and not _TYPE_ERROR_CALLABLE_RE.search(exc_msg)
          and _is_attr_store_instruction(frame, lasti=tb_lasti)
      ):
        recv_obj, prop_desc, attr_target_type, attr_target_sym = (
            _extract_type_error_attr_assign(
                frame, source_line, source_window, source_idx, namespace
            )
        )
        if recv_obj is not None and attr_target_sym:
          handled_setter = True
          error_kind = "wrong_type"
          target_type = attr_target_type
          target_symbol = attr_target_sym
          prop_doc = ""
          if prop_desc is not None and isinstance(prop_desc, _DESCRIPTOR_TYPES):
            prop_doc = _first_safe_doc_line(prop_desc)
          if prop_doc:
            signatures = [f"{target_symbol}: {prop_doc}"[:MAX_SINGLE_SIG_CHARS]]
          else:
            signatures = [
                f"{target_type}.{target_symbol} (property assignment)"[
                    :MAX_SINGLE_SIG_CHARS
                ]
            ]
          cand_names, collect_trunc = _collect_safe_attr_names(
              recv_obj,
              deadline=deadline,
              allow_com_typeinfo=allow_com_typeinfo,
          )
          truncated = truncated or collect_trunc
          closest_matches, rank_trunc = _rank_candidates(
              target_symbol,
              cand_names,
              max_matches=max_matches,
              deadline=deadline,
          )
          truncated = truncated or rank_trunc

      if not handled_setter:
        error_kind = "wrong_args"
        fn_obj, target_type, target_symbol = _extract_type_error_callable(
            exc,
            frame,
            source_line,
            source_window,
            source_idx,
            namespace,
            frame_lineno=tb_lineno,
            frame_lasti=tb_lasti,
        )
        if fn_obj is None or not target_symbol:
          exc_sigs, inferred_sym = _extract_pybind_exc_signatures(
              str(exc), target_symbol, max_signatures=sig_limit
          )
          if exc_sigs and (target_symbol or inferred_sym):
            target_symbol = target_symbol or inferred_sym
            signatures = exc_sigs
          else:
            return None
        elif "object is not callable" in exc_msg and isinstance(
            fn_obj, _DESCRIPTOR_TYPES
        ):
          error_kind = "not_callable_property"
          signatures = [f"{target_symbol} is a property (access without ())"]
        else:
          signatures = _extract_callable_signatures(
              fn_obj, target_symbol, max_signatures=sig_limit
          )
          if not signatures or all(
              _is_generic_star_args_sig(s) for s in signatures
          ):
            exc_sigs, _ = _extract_pybind_exc_signatures(
                str(exc), target_symbol, max_signatures=sig_limit
            )
            if exc_sigs:
              signatures = exc_sigs
          if (
              not signatures
              and "object is not callable" not in exc_msg
              and callable(_unwrap_static_descriptor(fn_obj))
          ):
            doc_line = _first_safe_doc_line(fn_obj)
            if doc_line:
              signatures = [
                  f"{target_symbol}: {doc_line}"[:MAX_SINGLE_SIG_CHARS]
              ]
          if not signatures:
            return None

    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
    payload: dict[str, Any] = {
        "engine": str(engine or "python"),
        "version": str(version or ""),
        "error_kind": error_kind,
        "error_fingerprint": build_error_fingerprint(
            engine, target_type, target_symbol, error_kind
        ),
        "target_type": target_type,
        "target_symbol": target_symbol,
        "closest_matches": closest_matches,
        "signatures": signatures[:sig_limit],
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
    }
    return _enforce_payload_budget(payload, max_bytes=max_bytes)
  except BaseException:  # pylint: disable=broad-exception-caught
    return None


def _extract_com_error_fields(
    exc: BaseException | None,
    hresult: int | None,
    arg_error_index: int | None,
) -> tuple[int | None, int | None]:
  """Extracts `(normalized_hresult, arg_error_index)` from a COM exception."""
  resolved_hr = _normalize_hresult(hresult)
  resolved_arg = arg_error_index
  if exc is not None:
    if resolved_hr is None:
      raw_hr = getattr(exc, "hresult", None)
      if raw_hr is None and getattr(exc, "args", None):
        first_arg = exc.args[0]
        if isinstance(first_arg, int) and not isinstance(first_arg, bool):
          raw_hr = first_arg
      resolved_hr = _normalize_hresult(raw_hr)
    if resolved_arg is None and getattr(exc, "args", None):
      if (
          len(exc.args) >= 4
          and isinstance(exc.args[3], int)
          and not isinstance(exc.args[3], bool)
      ):
        resolved_arg = exc.args[3]
  return resolved_hr, resolved_arg


def _format_vt_type(type_desc: Any, depth: int = 0) -> str:
  """Formats a COM `TYPEDESC` or `ELEMDESC` tuple as a short type name."""
  if depth > 6:
    return "any"
  if isinstance(type_desc, int):
    base_vt = type_desc & 0x0FFF
    is_array = bool(type_desc & 0x2000)
    is_byref = bool(type_desc & 0x4000)
    name = _VT_TYPE_NAMES.get(base_vt, f"vt{base_vt}")
    if is_array:
      name = f"array[{name}]"
    if is_byref:
      name = f"{name}*"
    return name
  if isinstance(type_desc, (tuple, list)) and type_desc:
    first = type_desc[0]
    if isinstance(first, int):
      if (first & 0x0FFF) == 26 and len(type_desc) >= 2:
        inner = _format_vt_type(type_desc[1], depth + 1)
        return inner if inner.endswith("*") else f"{inner}*"
      return _format_vt_type(first, depth + 1)
    if isinstance(first, (tuple, list)):
      return _format_vt_type(first, depth + 1)
    return str(first)
  return "any"


def _format_com_funcdesc(
    func_desc: Any,
    names: Sequence[str],
) -> str:
  """Formats a read-only `ITypeInfo` FUNCDESC + GetNames tuple."""
  method_name = str(names[0]) if names else "unknown"
  param_names = list(names[1:]) if len(names) > 1 else []
  raw_args = getattr(func_desc, "args", ()) or ()
  c_params_opt = int(getattr(func_desc, "cParamsOpt", 0) or 0)

  formatted_params: list[str] = []
  for idx, arg_spec in enumerate(raw_args):
    p_name = param_names[idx] if idx < len(param_names) else f"arg{idx}"
    vt_str = "any"
    flags_int = 0
    if isinstance(arg_spec, (tuple, list)):
      if arg_spec:
        vt_str = _format_vt_type(arg_spec[0])
      if len(arg_spec) >= 2 and isinstance(arg_spec[1], int):
        flags_int = arg_spec[1]
    elif isinstance(arg_spec, int):
      vt_str = _format_vt_type(arg_spec)

    qualifiers: list[str] = []
    if flags_int & _PARAMFLAG_FOPT:
      qualifiers.append("opt")
    if (flags_int & _PARAMFLAG_FOUT) and not (flags_int & _PARAMFLAG_FIN):
      qualifiers.append("out")
    qual_suffix = f" [{'|'.join(qualifiers)}]" if qualifiers else ""
    formatted_params.append(f"{p_name}: {vt_str}{qual_suffix}")

  ret_desc = getattr(func_desc, "rettype", None)
  ret_str = _format_vt_type(ret_desc) if ret_desc is not None else "any"
  total_params = len(raw_args)
  params_joined = ", ".join(formatted_params)
  if len(params_joined) > 140:
    params_joined = params_joined[:137] + "..."
  opt_label = "varargs" if c_params_opt < 0 else f"{c_params_opt} optional"
  sig = (
      f"{method_name}({params_joined}) -> {ret_str}"
      f" ({total_params} params, {opt_label})"
  )
  return sig[:MAX_SINGLE_SIG_CHARS]


def _get_ole_dispatch_readonly(target_obj: Any) -> Any:
  """Retrieves `_oleobj_` or raw dispatch handle without COM property calls."""
  if target_obj is None:
    return None
  try:
    ole = inspect.getattr_static(target_obj, "_oleobj_")
    if ole is not None:
      return ole
  except AttributeError:
    pass
  # Accept raw IDispatch / test double exposing GetTypeInfoCount directly.
  try:
    if inspect.getattr_static(target_obj, "GetTypeInfoCount", None) is not None:
      return target_obj
  except AttributeError:
    pass
  return None


def _has_com_dispatch_surface(target_obj: Any) -> bool:
  """Returns True if `target_obj` is a COM dispatch / gen_py wrapper."""
  if target_obj is None or isinstance(target_obj, (type, types.ModuleType)):
    return False
  if _get_ole_dispatch_readonly(target_obj) is not None:
    return True
  for attr in ("_prop_map_get_", "_prop_map_put_"):
    if isinstance(inspect.getattr_static(target_obj, attr, None), Mapping):
      return True
  if inspect.getattr_static(target_obj, "_olerepr_", None) is not None:
    return True
  return False


def _inspect_com_typeinfo_readonly(
    target_obj: Any,
    *,
    deadline: float,
    allow_live_ole: bool = True,
) -> tuple[str, list[str], dict[str, list[str]], bool]:
  """Reads COM interface name, members, and signatures without COM calls."""
  interface_name = ""
  all_names: list[str] = []
  seen_names: set[str] = set()
  func_sigs_by_name: dict[str, list[str]] = {}
  truncated = False

  def _add_member(name: str) -> None:
    if (
        isinstance(name, str)
        and name
        and not name.startswith("_")
        and name not in _COM_BASE_METHODS
        and name not in seen_names
    ):
      seen_names.add(name)
      all_names.append(name)

  live_ole_enumerated = False
  ole = _get_ole_dispatch_readonly(target_obj) if allow_live_ole else None
  if ole is not None and time.monotonic() <= deadline:
    try:
      if int(ole.GetTypeInfoCount()) > 0:
        type_info = ole.GetTypeInfo(0)
        if type_info is not None:
          type_attr = type_info.GetTypeAttr()
          c_funcs = min(
              int(getattr(type_attr, "cFuncs", 0) or 0), MAX_COM_FUNCS
          )
          c_vars = min(int(getattr(type_attr, "cVars", 0) or 0), MAX_COM_VARS)
          try:
            doc_tuple = type_info.GetDocumentation(-1)
            if doc_tuple and doc_tuple[0]:
              interface_name = str(doc_tuple[0])
          except BaseException:  # pylint: disable=broad-exception-caught
            pass

          for idx in range(c_funcs):
            if time.monotonic() > deadline:
              truncated = True
              break
            try:
              func_desc = type_info.GetFuncDesc(idx)
              names = type_info.GetNames(func_desc.memid)
            except BaseException:  # pylint: disable=broad-exception-caught
              continue
            if not names or not names[0]:
              continue
            member_name = str(names[0])
            if member_name in _COM_BASE_METHODS or member_name.startswith("_"):
              continue
            _add_member(member_name)
            sig_text = _format_com_funcdesc(func_desc, names)
            func_sigs_by_name.setdefault(member_name, []).append(sig_text)

          for idx in range(c_vars):
            if time.monotonic() > deadline:
              truncated = True
              break
            try:
              var_desc = type_info.GetVarDesc(idx)
              names = type_info.GetNames(var_desc.memid)
            except BaseException:  # pylint: disable=broad-exception-caught
              continue
            if names and names[0]:
              _add_member(str(names[0]))
          if all_names:
            live_ole_enumerated = True
    except BaseException:  # pylint: disable=broad-exception-caught
      pass

  # Supplement with static win32com gen_py / CDispatch metadata dicts without
  # triggering dynamic __getattr__ or mixing in CDispatch helper methods.
  has_prop_map = False
  for attr in ("_prop_map_put_", "_prop_map_get_"):
    if time.monotonic() > deadline:
      truncated = True
      break
    prop_map = inspect.getattr_static(target_obj, attr, None)
    if isinstance(prop_map, Mapping):
      has_prop_map = True
      for key in prop_map.keys():
        if isinstance(key, str):
          _add_member(key)

  olerepr = inspect.getattr_static(target_obj, "_olerepr_", None)
  if olerepr is not None and time.monotonic() <= deadline:
    if not interface_name:
      default_name = inspect.getattr_static(
          olerepr, "defaultDispatchName", None
      )
      if isinstance(default_name, str) and default_name:
        interface_name = default_name
    for attr in ("propMapPut", "propMapGet", "propMap", "mapFuncs"):
      if time.monotonic() > deadline:
        truncated = True
        break
      sub_map = inspect.getattr_static(olerepr, attr, None)
      if isinstance(sub_map, Mapping):
        for key in sub_map.keys():
          if isinstance(key, str):
            _add_member(key)

  # Early-bound win32com.gen_py DispatchBaseClass wrappers store properties in
  # `_prop_map_*` while generated COM methods live on `type(target_obj)`. When
  # live ITypeInfo was not enumerated, merge generated methods from the class
  # MRO (excluding base wrapper/dict helpers) so methods are never hidden.
  if (
      not live_ole_enumerated
      and has_prop_map
      and olerepr is None
      and time.monotonic() <= deadline
  ):
    try:
      mro = type(target_obj).__mro__
    except AttributeError:
      mro = (type(target_obj),)
    for owner_cls in mro:
      if owner_cls.__name__ in _COM_WRAPPER_SKIP_BASE_NAMES:
        continue
      try:
        cls_dict = object.__getattribute__(owner_cls, "__dict__")
      except AttributeError:
        continue
      if not isinstance(cls_dict, Mapping):
        continue
      for attr_name in cls_dict.keys():
        if time.monotonic() > deadline:
          truncated = True
          break
        if (
            isinstance(attr_name, str)
            and attr_name not in _COM_WRAPPER_HELPER_METHODS
        ):
          _add_member(attr_name)

  return interface_name, all_names, func_sigs_by_name, truncated


def _pad_com_member_suggestions(
    target_symbol: str,
    all_names: Sequence[str],
    closest_matches: Sequence[str],
    *,
    max_matches: int,
) -> list[str]:
  """Pads COM suggestions when empty or when the interface is small."""
  limit = max(0, min(int(max_matches), MAX_CLOSEST_MATCHES))
  if limit == 0 or not all_names:
    return list(closest_matches)[:limit]
  include_private = target_symbol.startswith("_")
  public_names = [
      name
      for name in dict.fromkeys(all_names)
      if isinstance(name, str)
      and name
      and name != target_symbol
      and (include_private or not name.startswith("_"))
  ]
  selected = list(closest_matches)[:limit]
  if not selected or len(public_names) <= limit:
    selected_set = set(selected)
    for name in sorted(public_names):
      if name not in selected_set and len(selected) < limit:
        selected_set.add(name)
        selected.append(name)
  return selected[:limit]


def introspect_com_exception(
    exc: BaseException | None = None,
    *,
    engine: str = "com",
    version: str = "",
    hresult: int | None = None,
    arg_error_index: int | None = None,
    target_obj: Any = None,
    target_symbol: str = "",
    namespace: Mapping[str, Any] | None = None,
    user_source: str = "",
    user_filenames: Sequence[str] = DEFAULT_USER_FILENAMES,
    budget_s: float = DEFAULT_BUDGET_S,
    max_matches: int = MAX_CLOSEST_MATCHES,
    max_signatures: int = MAX_SIGNATURES,
    max_bytes: int = MAX_PAYLOAD_BYTES,
) -> dict[str, Any] | None:
  """Introspects a COM dispatch error via read-only `ITypeInfo` metadata.

  Handles `DISP_E_UNKNOWNNAME`, `DISP_E_TYPEMISMATCH`, `DISP_E_BADPARAMCOUNT`,
  `DISP_E_PARAMNOTOPTIONAL`, and win32com `CDispatch`/`gen_py` `AttributeError`
  (including `Property '<unknown>.X' can not be set.` and `Item.Name`).
  Immediately returns `None` on RPC/hang/crash HRESULTs or `XToolkitCommError`
  without touching the COM object.

  Args:
    exc: Optional COM exception instance.
    engine: CAD engine / suite name (e.g. "solidworks", "creo").
    version: Optional engine version string.
    hresult: Optional COM HRESULT (signed or unsigned 32-bit int).
    arg_error_index: Optional failing argument index from `com_error`.
    target_obj: Optional COM dispatch wrapper or raw `IDispatch` object.
    target_symbol: Optional invoked method/property name.
    namespace: Optional execution namespace for frame receiver fallback.
    user_source: Optional user script source string for line lookup.
    user_filenames: Filename patterns identifying user code frames.
    budget_s: Maximum wall-clock seconds allowed (clamped `< 0.2s`).
    max_matches: Maximum closest matches to return (`<= 8`).
    max_signatures: Maximum signatures to return (`<= 4`).
    max_bytes: Maximum serialized JSON payload bytes (`<= 1536`).

  Returns:
    A bounded JSON-serializable dict, or `None` if skipped, unsupported, no
    `ITypeInfo` is available, or any error occurred.
  """
  # Fail-open top-level guard: introspection must never mask the real exception.
  try:
    start_ts, deadline = _deadline_from_budget(budget_s)
    if exc is not None:
      exc_type_name = type(exc).__name__
      if "XToolkitCommError" in exc_type_name or "XToolkitCommError" in str(
          exc
      ):
        return None

    norm_hr, resolved_arg_idx = _extract_com_error_fields(
        exc, hresult, arg_error_index
    )
    if is_rpc_or_crash_hresult(norm_hr):
      return None

    error_kind = (
        _COM_ERROR_KIND_BY_HRESULT.get(norm_hr, "")
        if norm_hr is not None
        else ""
    )
    is_com_attr_error = False
    extracted_attr = ""
    frame_obj: Any = None
    has_frame_obj = False
    frame_attr = ""
    if not error_kind and isinstance(exc, AttributeError):
      # Native Python 3.10+ `None.attr` AttributeErrors have `exc.obj is None`
      # and `exc.name` set; return None immediately so they are never
      # misattributed to another COM object on the same statement.
      exc_obj_native = getattr(exc, "obj", _MISSING)
      if exc_obj_native is None and getattr(exc, "name", None) is not None:
        return None
      extracted_attr, is_prop_set = _extract_missing_attr_name(exc)
      if not extracted_attr and not target_symbol:
        frame_obj, has_frame_obj, frame_attr = _find_com_dispatch_frame_target(
            exc.__traceback__
        )
        extracted_attr = frame_attr
      if extracted_attr or target_symbol:
        is_com_attr_error = True
        error_kind = (
            "com_property_cannot_be_set" if is_prop_set else "com_unknown_name"
        )
    if not error_kind:
      return None

    resolved_obj = target_obj
    resolved_sym = str(target_symbol or extracted_attr)
    if resolved_obj is None and isinstance(exc, AttributeError):
      exc_obj = getattr(exc, "obj", _MISSING)
      if exc_obj is not _MISSING and exc_obj is not None:
        resolved_obj = exc_obj
    if (resolved_obj is None or not resolved_sym) and exc is not None:
      if not has_frame_obj:
        frame_obj, has_frame_obj, frame_attr = _find_com_dispatch_frame_target(
            exc.__traceback__
        )
      if has_frame_obj:
        if resolved_obj is None:
          resolved_obj = frame_obj
        if not resolved_sym and frame_attr:
          resolved_sym = frame_attr
    if (resolved_obj is None or not resolved_sym) and exc is not None:
      frame, tb_lineno, _ = _find_innermost_user_traceback(
          exc.__traceback__, user_filenames
      )
      if frame is not None:
        source_line, source_window, source_idx = _get_frame_source_lines(
            frame, user_source, user_filenames, lineno=tb_lineno
        )
      else:
        source_line, source_window, source_idx = "", [], 0
      tree = _try_parse_statement(source_line, source_window, source_idx)
      if tree is not None:
        for node in ast.walk(tree):
          if isinstance(node, ast.Attribute):
            if resolved_sym and node.attr != resolved_sym:
              continue
            found_recv, recv = _resolve_static_expr(
                node.value, frame, namespace
            )
            if found_recv:
              if resolved_obj is None:
                resolved_obj = recv
              if not resolved_sym:
                resolved_sym = node.attr
              break

    if not _has_com_dispatch_surface(resolved_obj):
      return None
    if time.monotonic() > deadline:
      return None

    target_type, all_names, func_sigs_by_name, truncated = (
        _inspect_com_typeinfo_readonly(resolved_obj, deadline=deadline)
    )
    if not all_names and not target_type:
      return None
    if not target_type:
      target_type = type(resolved_obj).__name__
    if is_com_attr_error and not resolved_sym:
      return None

    closest_matches, rank_trunc = _rank_candidates(
        resolved_sym,
        all_names,
        max_matches=max_matches,
        deadline=deadline,
    )
    truncated = truncated or rank_trunc
    closest_matches = _pad_com_member_suggestions(
        resolved_sym,
        all_names,
        closest_matches,
        max_matches=max_matches,
    )

    sig_limit = max(0, min(int(max_signatures), MAX_SIGNATURES))
    signatures: list[str] = []
    sig_seen: set[str] = set()

    def _add_sigs_for(name: str) -> None:
      for sig_str in func_sigs_by_name.get(name, ()):
        if sig_str not in sig_seen and len(signatures) < sig_limit:
          sig_seen.add(sig_str)
          signatures.append(sig_str)

    if resolved_sym:
      _add_sigs_for(resolved_sym)
    for match_name in closest_matches:
      if len(signatures) >= sig_limit:
        break
      _add_sigs_for(match_name)

    hr_label = (
        _COM_HRESULT_LABEL.get(norm_hr, error_kind)
        if norm_hr is not None
        else error_kind
    )
    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
    payload: dict[str, Any] = {
        "engine": str(engine or "com"),
        "version": str(version or ""),
        "error_kind": error_kind,
        "error_fingerprint": build_error_fingerprint(
            engine, target_type, resolved_sym, hr_label
        ),
        "target_type": target_type,
        "target_symbol": resolved_sym,
        "closest_matches": closest_matches,
        "signatures": signatures[:sig_limit],
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
    }
    if resolved_arg_idx is not None:
      payload["arg_error_index"] = int(resolved_arg_idx)
    return _enforce_payload_budget(payload, max_bytes=max_bytes)
  except BaseException:  # pylint: disable=broad-exception-caught
    return None


def format_skill_introspection(
    *,
    error_kind: str,
    target_symbol: str,
    candidates: Sequence[str],
    engine: str = "allegro",
    version: str = "",
    target_type: str = "",
    signatures: Sequence[str] = (),
    budget_s: float = DEFAULT_BUDGET_S,
    max_matches: int = MAX_CLOSEST_MATCHES,
    max_signatures: int = MAX_SIGNATURES,
    max_bytes: int = MAX_PAYLOAD_BYTES,
) -> dict[str, Any] | None:
  """Fuzzy-ranks Allegro SKILL candidates and formats a bounded payload.

  Args:
    error_kind: Error kind (e.g. "skill_undef_fn" or "skill_bad_attr").
    target_symbol: Missing SKILL function or dbid attribute name.
    candidates: Raw candidate symbol names collected from SKILL runtime.
    engine: Engine name (defaults to "allegro").
    version: Optional Allegro version string (e.g. "SPB24.1").
    target_type: Optional dbid object type (e.g. "dbid:symbol").
    signatures: Optional pre-formatted signatures.
    budget_s: Maximum wall-clock seconds allowed (clamped `< 0.2s`).
    max_matches: Maximum closest matches to return (`<= 8`).
    max_signatures: Maximum signatures to return (`<= 4`).
    max_bytes: Maximum serialized JSON payload bytes (`<= 1536`).

  Returns:
    A bounded JSON-serializable dict, or `None` if `target_symbol` is empty or
    any error occurred.
  """
  # Fail-open top-level guard: introspection must never mask the real exception.
  try:
    sym = str(target_symbol or "").strip()
    if not sym:
      return None
    start_ts, deadline = _deadline_from_budget(budget_s)
    closest_matches, truncated = _rank_candidates(
        sym,
        candidates,
        max_matches=max_matches,
        deadline=deadline,
    )
    sig_limit = max(0, min(int(max_signatures), MAX_SIGNATURES))
    clean_sigs = [
        s.strip()[:MAX_SINGLE_SIG_CHARS]
        for s in signatures
        if isinstance(s, str) and s.strip()
    ][:sig_limit]
    kind = str(error_kind or "skill_undef_fn")
    elapsed_ms = round((time.monotonic() - start_ts) * 1000.0, 2)
    payload: dict[str, Any] = {
        "engine": str(engine or "allegro"),
        "version": str(version or ""),
        "error_kind": kind,
        "error_fingerprint": build_error_fingerprint(
            engine, target_type, sym, kind
        ),
        "target_type": str(target_type or ""),
        "target_symbol": sym,
        "closest_matches": closest_matches,
        "signatures": clean_sigs,
        "elapsed_ms": elapsed_ms,
        "truncated": truncated,
    }
    return _enforce_payload_budget(payload, max_bytes=max_bytes)
  except BaseException:  # pylint: disable=broad-exception-caught
    return None
