r"""Shared pure-stdlib TCP license preflight for commercial CAD/ECAD/CAE suites.

Provides a single canonical, zero-external-dependency, <1.5s fail-fast license
reachability gate usable across:
  - Local Python MCP adapters (`gemcad/*_adapter.py`).
  - Standalone Windows pool daemons (`C:\cad_pool`, `C:\sw_pool`).
  - Remote Uplink Python scripts via `script_loader` preambles.

Design invariants:
  - Pure Python stdlib only (Python 3.10+ syntax, eager-annotation safe).
  - Zero organization-specific hostnames, IPs, or internal imports; callers
    supply optional fallback endpoints explicitly.
  - Strict fail-open on live/already-licensed sessions, nodelocked `.lic`/`.alf`
    files, unconfigured/cloud/named-user suites, and `TEST_TMPDIR` unit tests
    (unless `allow_in_tests=True` or `GEMCAD_FORCE_LICENSE_PREFLIGHT=1`).
  - Thread-safe per-endpoint TTL cache (45s positive for 0ms warm hits, 3s
    negative for immediate recovery after VPN reconnect).
  - Hard wall-clock deadline cap using bounded daemon worker threads with
    immediate early-return as soon as ANY configured license server answers TCP
    connect, so hung OS DNS never blocks past `timeout_s` or delays process
    exit.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import functools
import importlib
import os
import pathlib
import queue
import re
import socket
import threading
import time
from typing import Any
import urllib.parse

DEFAULT_PREFLIGHT_TIMEOUT_S: float = 1.5
DEFAULT_POSITIVE_CACHE_TTL_S: float = 45.0
DEFAULT_NEGATIVE_CACHE_TTL_S: float = 3.0
DEFAULT_FLEXLM_PORT: int = 27000
DEFAULT_DSLS_PORT: int = 4085
DEFAULT_RLM_PORT: int = 5053
DEFAULT_MAX_WORKERS: int = 8

ERROR_CODE_LICENSE_UNREACHABLE: str = "license_unreachable"
GLOBAL_SKIP_ENV_VAR: str = "GEMCAD_SKIP_LICENSE_PREFLIGHT"
GLOBAL_FORCE_ENV_VAR: str = "GEMCAD_FORCE_LICENSE_PREFLIGHT"

_LP_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_LP_MAX_CACHE_ENTRIES = 512
_LP_MAX_LIC_FILE_BYTES = 512 * 1024
_LP_MAX_DIR_SCAN_FILES = 32

_LP_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_LP_FLEXLM_SERVER_LINE_RE = re.compile(
    r'^\s*SERVER\s+(\S+)\s+(?:"[^"]*"|\S+)(?:\s+(\d+)(?=\s|$|#))?',
    re.IGNORECASE,
)
_LP_RLM_HOST_LINE_RE = re.compile(
    r'^\s*HOST\s+(\S+)\s+(?:"[^"]*"|\S+)(?:\s+(\d+)(?=\s|$|#))?',
    re.IGNORECASE,
)
_LP_DSLS_HOST_PORT_RE = re.compile(
    r"^(?:\[([0-9A-Fa-f:]+)\]|([^\s@:/\\]+)):(\d{1,5})$"
)
_LP_BARE_HOST_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$"
)
_LP_URL_PORT_PREFIX_RE = re.compile(r"^\d{1,5}(?:$|[/:?#])")
_LP_STANDALONE_PORT_PREFIX_RE = re.compile(r"^\d{1,5}(?:$|:)")

_LP_CACHE_LOCK = threading.Lock()
# Maps (host_lower, port) -> (reachable, expires_at_monotonic, detail).
_LP_ENDPOINT_CACHE: dict[tuple[str, int], tuple[bool, float, str]] = {}

_LP_SUITE_REMEDIATION_HINTS: dict[str, str] = {
    "allegro": (
        "Verify corporate VPN / network connectivity to the Cadence FlexNet"
        " license server (`CDS_LIC_FILE` / `LM_LICENSE_FILE`, typically port"
        " 5280)."
    ),
    "sigrity": (
        "Verify corporate VPN / network connectivity to the Cadence FlexNet"
        " license server (`CDS_LIC_FILE` / `LM_LICENSE_FILE`, typically port"
        " 5280)."
    ),
    "creo": (
        "Verify corporate VPN / network connectivity to the PTC FlexNet"
        " license server (`PTC_D_LICENSE_FILE` / `LM_LICENSE_FILE`, typically"
        " port 7788)."
    ),
    "solidworks": (
        "Verify corporate VPN / network connectivity to the SolidNetWork"
        " License Manager server (`SW_D_LICENSE_FILE` / `LM_LICENSE_FILE`,"
        " typically port 25734)."
    ),
    "nx": (
        "Verify corporate VPN / network connectivity to the Siemens NX / SALT"
        " license server (`SPLM_LICENSE_SERVER` / `SALT_LICENSE_SERVER` /"
        " `UGS_LICENSE_SERVER`, typically port 28000 or 29000)."
    ),
    "catia": (
        "Verify corporate VPN / network connectivity to the Dassault Systemes"
        " License Server (`DSLicSrv.txt` / `DSLS_CONFIG`, typically port 4085)"
        " or configured RLM/FlexNet server."
    ),
    "autodesk": (
        "Verify corporate VPN / network connectivity to the Autodesk network"
        " license server (`ADSKFLEX_LICENSE_FILE` / `LM_LICENSE_FILE`,"
        " typically port 27005 or 27000), or switch to Named-User sign-in."
    ),
    "altium": (
        "Verify network connectivity to the Altium Private License Server"
        " (`ALTIUM_LICENSE_SERVER` / `AD_LICENSE_SERVER`) or sign in to Altium"
        " 365."
    ),
    "ansys": (
        "Verify corporate VPN / network connectivity to the Ansys FlexNet"
        " license server (`ANSYSLMD_LICENSE_FILE` / `LM_LICENSE_FILE`,"
        " typically port 1055)."
    ),
    "abaqus": (
        "Verify corporate VPN / network connectivity to the SIMULIA Abaqus"
        " license server (`ABAQUSLM_LICENSE_FILE` / `DSLS_LICENSE_FILE` /"
        " `LM_LICENSE_FILE`)."
    ),
    "floefd": (
        "Verify corporate VPN / network connectivity to the Siemens Simcenter"
        " FloEFD license server (`SALT_LICENSE_SERVER` / `MGLS_LICENSE_FILE` /"
        " `EFD_LICENSE_SERVER` / `LM_LICENSE_FILE`)."
    ),
    "comsol": (
        "Verify corporate VPN / network connectivity to the COMSOL FlexNet"
        " license server (`LMCOMSOL_LICENSE_FILE` / `LM_LICENSE_FILE`,"
        " typically port 1718)."
    ),
    "matlab": (
        "Verify corporate VPN / network connectivity to the MathWorks FlexNet"
        " license server (`MLM_LICENSE_FILE` / `LM_LICENSE_FILE`, typically"
        " port 27000)."
    ),
    "ads": (
        "Verify corporate VPN / network connectivity to the Keysight ADS"
        " FlexNet license server (`ADS_LICENSE_FILE` /"
        " `AGILEESOFD_LICENSE_FILE`, typically port 27001)."
    ),
    "cst": (
        "Verify corporate VPN / network connectivity to the CST Studio Suite"
        " license server (`CSTD_LICENSE_FILE` / `CST_LICENSE_FILE` /"
        " `LM_LICENSE_FILE`, typically port 27000 or DSLS 4085)."
    ),
}


@dataclasses.dataclass(frozen=True)
class ParsedLicenseSpec:
  """Result of parsing a raw license spec string (`port@host`, paths, DSLS)."""

  endpoints: tuple[tuple[str, int], ...] = ()
  file_paths: tuple[str, ...] = ()
  has_nodelocked_or_local_file: bool = False
  unresolved_tokens: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class DiscoveredLicenseEndpoints:
  """Aggregated license endpoints discovered across env, registry, and files."""

  suite: str
  endpoints: tuple[tuple[str, int], ...] = ()
  sources: tuple[str, ...] = ()
  has_nodelocked_or_local_file: bool = False
  used_defaults: bool = False


@dataclasses.dataclass(frozen=True)
class LicensePreflightSpec:
  """Declarative configuration for discovering and probing a suite's license."""

  suite: str
  env_vars: tuple[str, ...] = ()
  registry_values: tuple[tuple[str, str, str], ...] = ()
  file_candidates: tuple[str, ...] = ()
  default_port: int = DEFAULT_FLEXLM_PORT
  default_endpoints: tuple[tuple[str, int], ...] = ()
  allow_default_endpoints_when_unconfigured: bool = True
  dsls_format: bool = False
  timeout_s: float = DEFAULT_PREFLIGHT_TIMEOUT_S
  positive_ttl_s: float = DEFAULT_POSITIVE_CACHE_TTL_S
  negative_ttl_s: float = DEFAULT_NEGATIVE_CACHE_TTL_S
  skip_env_var: str = ""
  remediation_hint: str = ""


def _is_truthy_env(value: str | None) -> bool:
  return str(value or "").strip().lower() in _LP_TRUTHY_ENV_VALUES


def _is_valid_port(port: Any) -> bool:
  try:
    port_i = int(port)
  except (TypeError, ValueError):
    return False
  return 1 <= port_i <= 65535


def _normalize_host(raw_host: str) -> str:
  host = str(raw_host or "").strip()
  if host.startswith("[") and host.endswith("]"):
    host = host[1:-1].strip()
  if not host or any(ch.isspace() for ch in host):
    return ""
  if "/" in host or "\\" in host:
    return ""
  return host


def _format_endpoint(host: str, port: int) -> str:
  clean_host = _normalize_host(host)
  if ":" in clean_host:
    return f"[{clean_host}]:{int(port)}"
  return f"{clean_host}:{int(port)}"


def _normalize_endpoints(
    endpoints: Sequence[tuple[str, int]],
) -> tuple[tuple[str, int], ...]:
  """Validates and deduplicates `(host, port)` pairs preserving order."""
  deduped: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  for item in endpoints:
    if not isinstance(item, (tuple, list)) or len(item) != 2:
      continue
    host = _normalize_host(str(item[0]))
    if not host or not _is_valid_port(item[1]):
      continue
    port = int(item[1])
    key = (host.lower(), port)
    if key not in seen:
      seen.add(key)
      deduped.append((host, port))
  return tuple(deduped)


def _split_posix_colons(chunk: str) -> list[str]:
  """Splits a POSIX `:`-delimited chunk while preserving URLs, IPv6, & drives."""
  clean = chunk.strip()
  if not clean:
    return []
  if _LP_DSLS_HOST_PORT_RE.match(clean):
    return [clean]

  parts: list[str] = []
  cur: list[str] = []
  in_brackets = False
  idx = 0
  n = len(clean)
  while idx < n:
    ch = clean[idx]
    if ch == "[":
      in_brackets = True
      cur.append(ch)
      idx += 1
      continue
    if ch == "]":
      in_brackets = False
      cur.append(ch)
      idx += 1
      continue
    if ch == ":" and not in_brackets:
      cur_str = "".join(cur)
      rest = clean[idx + 1 :]
      # Preserve `http://` / `https://` scheme or Windows drive `C:\` / `C:/`.
      if rest.startswith("//") and cur_str.lower() in ("http", "https"):
        cur.append(ch)
        idx += 1
        continue
      if len(cur_str) == 1 and cur_str.isalpha() and rest[:1] in ("\\", "/"):
        cur.append(ch)
        idx += 1
        continue
      if (
          cur_str.lower().startswith(("http://", "https://"))
          and ":" not in re.sub(r"\[[^\]]*\]", "", cur_str.split("://", 1)[1])
          and _LP_URL_PORT_PREFIX_RE.match(rest)
      ):
        # Keep the single `:port` colon attached to `http(s)://host:port`
        # without swallowing a following `:port@host` entry.
        cur.append(ch)
        idx += 1
        continue
      if (
          cur_str.startswith("[")
          and cur_str.endswith("]")
          and _LP_STANDALONE_PORT_PREFIX_RE.match(rest)
      ):
        # Keep `:port` attached to a bracketed IPv6 host `[::1]:port` in a
        # POSIX `:`-delimited list.
        cur.append(ch)
        idx += 1
        continue
      tok = cur_str.strip()
      if tok:
        parts.append(tok)
      cur = []
      idx += 1
      continue
    cur.append(ch)
    idx += 1
  tail = "".join(cur).strip()
  if tail:
    parts.append(tail)
  return parts


def _split_spec_tokens(raw_value: str, *, is_windows: bool) -> list[str]:
  """Splits a raw license spec into individual tokens safely across OSes."""
  tokens: list[str] = []
  for chunk in re.split(r"[;,\r\n]+", str(raw_value or "")):
    clean = chunk.strip().strip("\"'")
    if not clean:
      continue
    if is_windows:
      tokens.append(clean)
    else:
      for sub in _split_posix_colons(clean):
        sub_clean = sub.strip().strip("\"'")
        if sub_clean:
          tokens.append(sub_clean)
  return tokens


def _parse_url_endpoint(tok: str) -> tuple[str, int] | None:
  """Parses `http(s)://host[:port]/...` into `(host, port)`."""
  if not tok.lower().startswith(("http://", "https://")):
    return None
  try:
    parsed = urllib.parse.urlsplit(tok)
  except ValueError:
    return None
  host = _normalize_host(parsed.hostname or "")
  if not host:
    return None
  try:
    port = parsed.port
  except ValueError:
    return None
  if port is None:
    port = 443 if parsed.scheme.lower() == "https" else 80
  if not _is_valid_port(port):
    return None
  return (host, int(port))


def _parse_port_at_host(
    tok: str, *, default_port: int
) -> tuple[str, int] | None:
  """Parses `port@host`, `@host`, or `port@[ipv6]`."""
  if "@" not in tok:
    return None
  port_part, host_part = tok.split("@", 1)
  port_s = port_part.strip()
  if port_s:
    if not (port_s.isascii() and port_s.isdigit()):
      return None
    port = int(port_s)
  else:
    port = int(default_port)
  if not _is_valid_port(port):
    return None
  host = _normalize_host(host_part)
  if not host:
    return None
  return (host, port)


def _parse_host_port(tok: str) -> tuple[str, int] | None:
  """Parses DSLS / RLM `host:port` or `[ipv6]:port`."""
  match = _LP_DSLS_HOST_PORT_RE.match(tok)
  if not match:
    return None
  raw_host = match.group(1) or match.group(2) or ""
  port_s = match.group(3)
  host = _normalize_host(raw_host)
  if not host or not _is_valid_port(port_s):
    return None
  return (host, int(port_s))


def parse_license_file_servers(
    path: str | os.PathLike[str],
    *,
    default_port: int = DEFAULT_FLEXLM_PORT,
    dsls_format: bool = False,
) -> tuple[tuple[tuple[str, int], ...], bool]:
  """Parses remote server endpoints from a `.lic`, `.dat`, or `DSLicSrv.txt`.

  Distinguishes remote floating license files (`SERVER host hostid [port]`,
  RLM `HOST host hostid [port]`, or DSLS `host[:port]`) from standalone
  nodelocked license files (e.g. `.alf` or `.lic` with `FEATURE`/`INCREMENT`
  directives and no `SERVER` line, or `SERVER this_host`).

  Args:
    path: Filesystem path to an existing license file.
    default_port: Default TCP port when a `SERVER` line omits the port number.
    dsls_format: If True (or if basename is `DSLicSrv.txt`), parse DSLS
      `host[:port]` lines with default port `4085`.

  Returns:
    Tuple `(endpoints, has_nodelocked_or_local)` where `endpoints` is a
    deduplicated tuple of `(host, port)` pairs and `has_nodelocked_or_local`
    is True when the file represents a nodelocked or local standalone license.
  """
  file_path = pathlib.Path(os.path.expanduser(os.fspath(path)))
  if file_path.suffix.lower() == ".alf":
    try:
      return (), file_path.is_file()
    except OSError:
      return (), False
  try:
    with open(file_path, "rb") as fh:
      raw_bytes = fh.read(_LP_MAX_LIC_FILE_BYTES)
  except OSError:
    return (), False
  text = raw_bytes.decode("utf-8-sig", errors="replace")

  is_dsls = file_path.name.lower() == "dslicsrv.txt" or (
      bool(dsls_format) and file_path.suffix.lower() not in (".lic", ".dat")
  )
  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  has_directive = False
  saw_local_this_host = False

  def _add(host_s: str, port_i: int) -> None:
    clean_h = _normalize_host(host_s)
    if not clean_h or not _is_valid_port(port_i):
      return
    key = (clean_h.lower(), int(port_i))
    if key not in seen:
      seen.add(key)
      endpoints.append((clean_h, int(port_i)))

  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    if is_dsls and (line.startswith(";") or line.startswith("//")):
      continue
    # Strip trailing inline comments for DSLS lines.
    if is_dsls and "#" in line:
      line = line.split("#", 1)[0].strip()
      if not line:
        continue

    flex_m = _LP_FLEXLM_SERVER_LINE_RE.match(line)
    if flex_m:
      host_tok = flex_m.group(1).strip()
      port_tok = flex_m.group(2)
      if host_tok.lower() == "this_host":
        saw_local_this_host = True
        continue
      port_val = int(port_tok) if port_tok else int(default_port)
      _add(host_tok, port_val)
      continue

    rlm_m = _LP_RLM_HOST_LINE_RE.match(line)
    if rlm_m:
      host_tok = rlm_m.group(1).strip()
      port_tok = rlm_m.group(2)
      if host_tok.lower() == "this_host":
        saw_local_this_host = True
        continue
      port_val = int(port_tok) if port_tok else DEFAULT_RLM_PORT
      _add(host_tok, port_val)
      continue

    if is_dsls:
      # DSLS DSLicSrv.txt lines contain one or more `host:port` (or bare `host`
      # -> 4085) entries separated by whitespace, commas, or semicolons.
      matched_any_dsls = False
      for tok in re.split(r"[\s,;]+", line):
        clean_tok = tok.strip()
        if not clean_tok:
          continue
        hp = _parse_host_port(clean_tok)
        if hp is not None:
          _add(hp[0], hp[1])
          matched_any_dsls = True
          continue
        if _LP_BARE_HOST_RE.match(clean_tok) and not clean_tok.isdigit():
          if clean_tok.lower() == "this_host":
            saw_local_this_host = True
          else:
            _add(clean_tok, DEFAULT_DSLS_PORT)
          matched_any_dsls = True
      if matched_any_dsls:
        continue

    has_directive = True

  if saw_local_this_host:
    return tuple(endpoints), True
  if endpoints:
    return tuple(endpoints), False
  return (), has_directive


def parse_license_spec(
    raw_value: str,
    *,
    default_port: int = DEFAULT_FLEXLM_PORT,
    is_windows: bool | None = None,
    read_files: bool = True,
    dsls_format: bool = False,
) -> ParsedLicenseSpec:
  r"""Parses a license specification string into remote TCP endpoints and files.

  Handles FlexLM/RLM `port@host` and `@host` entries, FlexLM redundant triads
  (`,` / `;` / POSIX `:`), Windows drive-letter paths (`C:\...`), DSLS
  `host:port` entries, HTTP(S) license server URLs, and local `.lic`/`.dat`/
  `.alf`/`DSLicSrv.txt` files (or directories containing `.lic`/`.dat` files).

  Args:
    raw_value: Raw env var, registry value, or config string.
    default_port: Fallback port for `@host` or `SERVER` lines without a port.
    is_windows: Override OS path-separator semantics (`None` auto-detects from
      `os.name == "nt"`).
    read_files: Whether to inspect existing local license files on disk.
    dsls_format: Whether tokens/files should also be parsed as DSLS `host:port`
      (default port `4085`).

  Returns:
    `ParsedLicenseSpec` containing deduplicated `(host, port)` endpoints,
    resolved file paths, nodelocked flag, and any unrecognized tokens.
  """
  eff_win = (os.name == "nt") if is_windows is None else bool(is_windows)
  tokens = _split_spec_tokens(raw_value, is_windows=eff_win)

  endpoints: list[tuple[str, int]] = []
  seen_ep: set[tuple[str, int]] = set()
  file_paths: list[str] = []
  seen_files: set[str] = set()
  unresolved: list[str] = []
  has_nodelocked = False

  def _add_ep(host_s: str, port_i: int) -> None:
    clean_h = _normalize_host(host_s)
    if not clean_h or not _is_valid_port(port_i):
      return
    key = (clean_h.lower(), int(port_i))
    if key not in seen_ep:
      seen_ep.add(key)
      endpoints.append((clean_h, int(port_i)))

  def _add_file(path_s: str) -> None:
    if path_s not in seen_files:
      seen_files.add(path_s)
      file_paths.append(path_s)

  for tok in tokens:
    url_ep = _parse_url_endpoint(tok)
    if url_ep is not None:
      _add_ep(url_ep[0], url_ep[1])
      continue

    at_ep = _parse_port_at_host(tok, default_port=default_port)
    if at_ep is not None:
      _add_ep(at_ep[0], at_ep[1])
      continue

    if not _LP_WINDOWS_DRIVE_RE.match(tok):
      hp_ep = _parse_host_port(tok)
      if hp_ep is not None:
        _add_ep(hp_ep[0], hp_ep[1])
        continue

    if read_files:
      cand_path = pathlib.Path(os.path.expanduser(tok))
      is_file = False
      is_dir = False
      try:
        is_file = cand_path.is_file()
        if not is_file:
          is_dir = cand_path.is_dir()
      except OSError:
        is_file = False
        is_dir = False

      if is_file:
        _add_file(str(cand_path))
        file_eps, nodelocked = parse_license_file_servers(
            cand_path,
            default_port=default_port,
            dsls_format=dsls_format,
        )
        for h_s, p_i in file_eps:
          _add_ep(h_s, p_i)
        if nodelocked:
          has_nodelocked = True
        continue

      if is_dir:
        scanned = 0
        try:
          dir_files = sorted(
              p
              for p in cand_path.iterdir()
              if p.is_file()
              and (
                  p.suffix.lower() in (".lic", ".dat", ".alf")
                  or p.name.lower() == "dslicsrv.txt"
              )
          )
        except OSError:
          dir_files = []
        for sub_file in dir_files:
          if scanned >= _LP_MAX_DIR_SCAN_FILES:
            break
          scanned += 1
          _add_file(str(sub_file))
          file_eps, nodelocked = parse_license_file_servers(
              sub_file,
              default_port=default_port,
              dsls_format=dsls_format,
          )
          for h_s, p_i in file_eps:
            _add_ep(h_s, p_i)
          if nodelocked:
            has_nodelocked = True
        continue

    if (
        _LP_WINDOWS_DRIVE_RE.match(tok)
        or "/" in tok
        or "\\" in tok
        or tok.lower().endswith((".lic", ".dat", ".alf", ".txt"))
    ):
      _add_file(tok)
    elif dsls_format and _LP_BARE_HOST_RE.match(tok) and not tok.isdigit():
      _add_ep(tok, DEFAULT_DSLS_PORT)
    else:
      unresolved.append(tok)

  return ParsedLicenseSpec(
      endpoints=tuple(endpoints),
      file_paths=tuple(file_paths),
      has_nodelocked_or_local_file=has_nodelocked,
      unresolved_tokens=tuple(unresolved),
  )


def _read_winreg_value_native(
    hive_name: str, subkey: str, value_name: str
) -> str | None:
  """Reads a single string value from Windows Registry when running on Windows."""
  if os.name != "nt":
    return None
  winreg_mod: Any = None
  try:
    winreg_mod = importlib.import_module("winreg")
  except ImportError:
    return None
  if winreg_mod is None:
    return None
  hive_norm = str(hive_name or "").strip().upper()
  hive_map = {
      "HKLM": getattr(winreg_mod, "HKEY_LOCAL_MACHINE", None),
      "HKEY_LOCAL_MACHINE": getattr(winreg_mod, "HKEY_LOCAL_MACHINE", None),
      "HKCU": getattr(winreg_mod, "HKEY_CURRENT_USER", None),
      "HKEY_CURRENT_USER": getattr(winreg_mod, "HKEY_CURRENT_USER", None),
  }
  hive = hive_map.get(hive_norm)
  if hive is None:
    return None
  try:
    with winreg_mod.OpenKey(hive, subkey) as key_handle:
      val, _ = winreg_mod.QueryValueEx(key_handle, value_name)
    if val is None:
      return None
    if isinstance(val, (list, tuple)):
      return ";".join(str(v) for v in val if str(v).strip())
    return str(val).strip()
  except OSError:
    return None


def read_windows_registry_values(
    registry_values: Sequence[tuple[str, str, str]],
    *,
    read_registry_fn: Callable[[str, str, str], str | None] | None = None,
) -> list[tuple[str, str]]:
  r"""Reads `(hive, subkey, value_name)` entries from the Windows Registry.

  Args:
    registry_values: Sequence of `(hive, subkey, value_name)` tuples (e.g.
      `("HKLM", r"SOFTWARE\FLEXlm License Manager", "SW_D_LICENSE_FILE")`).
    read_registry_fn: Optional injectable reader `(hive, subkey, value_name) ->
      str | None` for hermetic testing on non-Windows hosts.

  Returns:
    List of `(source_label, value_string)` pairs for non-empty registry values.
  """
  reader = read_registry_fn or _read_winreg_value_native
  results: list[tuple[str, str]] = []
  for entry in registry_values:
    if len(entry) != 3:
      continue
    hive, subkey, val_name = entry
    try:
      raw = reader(str(hive), str(subkey), str(val_name))
    except Exception:  # pylint: disable=broad-exception-caught
      raw = None
    clean = str(raw or "").strip()
    if clean:
      results.append((f"registry:{hive}\\{subkey}\\{val_name}", clean))
  return results


def discover_license_endpoints(
    suite: str = "",
    *,
    spec: LicensePreflightSpec | None = None,
    env_vars: Sequence[str] = (),
    registry_values: Sequence[tuple[str, str, str]] = (),
    file_candidates: Sequence[str | os.PathLike[str]] = (),
    explicit_specs: Sequence[str | tuple[str, int]] = (),
    default_port: int = DEFAULT_FLEXLM_PORT,
    default_endpoints: Sequence[tuple[str, int]] = (),
    allow_default_endpoints_when_unconfigured: bool = True,
    dsls_format: bool = False,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
    read_files: bool = True,
    read_registry_fn: Callable[[str, str, str], str | None] | None = None,
) -> DiscoveredLicenseEndpoints:
  """Discovers TCP license endpoints across explicit specs, env, reg, and files.

  Precedence order:
    1. `explicit_specs` (raw spec strings or `(host, port)` pairs).
    2. `env_vars` (from `env` or `os.environ`).
    3. `registry_values` (Windows Registry via `winreg` or `read_registry_fn`).
    4. `file_candidates` (existing `.lic`, `.dat`, `.alf`, or `DSLicSrv.txt`).
    5. `default_endpoints` — used ONLY when
       `allow_default_endpoints_when_unconfigured` is True, no remote endpoints
       were found in steps 1-4, and no nodelocked/local license file was found.

  Args:
    suite: Canonical suite name (used if `spec` is not passed).
    spec: Optional `LicensePreflightSpec` providing suite defaults.
    env_vars: Extra environment variable names to inspect.
    registry_values: Extra Windows registry `(hive, subkey, value_name)` keys.
    file_candidates: Extra local license file paths to inspect.
    explicit_specs: Explicit raw spec strings or `(host, port)` tuples.
    default_port: Default port when omitted in `@host` or `SERVER` lines.
    default_endpoints: Fallback `(host, port)` endpoints when unconfigured.
    allow_default_endpoints_when_unconfigured: Set False for suites that
      commonly use Named-User / cloud auth when unconfigured.
    dsls_format: Enable DSLS `host[:port]` parsing (default port `4085`).
    env: Optional environment mapping (defaults to `os.environ`).
    is_windows: Override Windows separator handling (`None` auto-detects).
    read_files: Whether to read local `.lic`/`.dat`/`DSLicSrv.txt` files.
    read_registry_fn: Optional registry reader hook for unit tests.

  Returns:
    `DiscoveredLicenseEndpoints` with deduplicated endpoints, source tags, and
    nodelocked status.
  """
  eff_suite = (spec.suite if spec is not None else suite) or ""
  eff_env_vars = tuple(spec.env_vars if spec is not None else ()) + tuple(
      env_vars
  )
  eff_reg_vals = tuple(
      spec.registry_values if spec is not None else ()
  ) + tuple(registry_values)
  eff_files = tuple(spec.file_candidates if spec is not None else ()) + tuple(
      os.fspath(p) for p in file_candidates
  )
  eff_default_port = (
      spec.default_port if spec is not None else int(default_port)
  )
  eff_defaults = tuple(
      spec.default_endpoints if spec is not None else ()
  ) + tuple(default_endpoints)
  eff_allow_defaults = (
      spec.allow_default_endpoints_when_unconfigured
      if spec is not None
      else bool(allow_default_endpoints_when_unconfigured)
  )
  eff_dsls = (spec.dsls_format if spec is not None else False) or bool(
      dsls_format
  )
  eff_env = os.environ if env is None else env

  endpoints: list[tuple[str, int]] = []
  seen_ep: set[tuple[str, int]] = set()
  sources: list[str] = []
  seen_sources: set[str] = set()
  has_nodelocked = False

  def _add_ep(host_s: str, port_i: int, src_tag: str) -> None:
    clean_h = _normalize_host(host_s)
    if not clean_h or not _is_valid_port(port_i):
      return
    key = (clean_h.lower(), int(port_i))
    if key not in seen_ep:
      seen_ep.add(key)
      endpoints.append((clean_h, int(port_i)))
    if src_tag and src_tag not in seen_sources:
      seen_sources.add(src_tag)
      sources.append(src_tag)

  def _record_source(src_tag: str) -> None:
    if src_tag and src_tag not in seen_sources:
      seen_sources.add(src_tag)
      sources.append(src_tag)

  def _ingest_raw(raw_str: str, src_tag: str) -> None:
    nonlocal has_nodelocked
    parsed = parse_license_spec(
        raw_str,
        default_port=eff_default_port,
        is_windows=is_windows,
        read_files=read_files,
        dsls_format=eff_dsls,
    )
    for h_s, p_i in parsed.endpoints:
      _add_ep(h_s, p_i, src_tag)
    if parsed.has_nodelocked_or_local_file:
      has_nodelocked = True
      _record_source(src_tag)

  # 1. Explicit caller specs.
  for item in explicit_specs:
    if isinstance(item, (tuple, list)) and len(item) == 2:
      _add_ep(str(item[0]), int(item[1]), "explicit")
    elif isinstance(item, str) and item.strip():
      _ingest_raw(item, "explicit")

  # 2. Environment variables.
  for var_name in eff_env_vars:
    raw_val = str(eff_env.get(var_name) or "").strip()
    if raw_val:
      _ingest_raw(raw_val, f"env:{var_name}")

  # 3. Windows Registry values.
  if eff_reg_vals:
    for src_label, reg_val in read_windows_registry_values(
        eff_reg_vals, read_registry_fn=read_registry_fn
    ):
      _ingest_raw(reg_val, src_label)

  # 4. Candidate local files (`.lic`, `.dat`, `.alf`, `DSLicSrv.txt`).
  if read_files:
    for cand in eff_files:
      cand_str = str(cand or "").strip()
      if not cand_str:
        continue
      cand_path = pathlib.Path(os.path.expanduser(cand_str))
      try:
        exists_file = cand_path.is_file()
      except OSError:
        exists_file = False
      if not exists_file:
        continue
      file_eps, nodelocked = parse_license_file_servers(
          cand_path,
          default_port=eff_default_port,
          dsls_format=eff_dsls,
      )
      src_tag = f"file:{cand_path}"
      for h_s, p_i in file_eps:
        _add_ep(h_s, p_i, src_tag)
      if nodelocked:
        has_nodelocked = True
        _record_source(src_tag)

  # 5. Fallback default endpoints ONLY when unconfigured & not nodelocked.
  used_defaults = False
  if (
      not endpoints
      and not has_nodelocked
      and eff_allow_defaults
      and eff_defaults
  ):
    for h_s, p_i in _normalize_endpoints(eff_defaults):
      _add_ep(h_s, p_i, "default")
    used_defaults = bool(endpoints)

  return DiscoveredLicenseEndpoints(
      suite=eff_suite,
      endpoints=tuple(endpoints),
      sources=tuple(sources),
      has_nodelocked_or_local_file=has_nodelocked,
      used_defaults=used_defaults,
  )


def clear_license_preflight_cache() -> None:
  """Clears the module-level thread-safe TCP license reachability TTL cache."""
  with _LP_CACHE_LOCK:
    _LP_ENDPOINT_CACHE.clear()


def _cache_get(key: tuple[str, int], now: float) -> tuple[bool, str] | None:
  with _LP_CACHE_LOCK:
    entry = _LP_ENDPOINT_CACHE.get(key)
    if entry is None:
      return None
    reachable, expires_at, detail = entry
    if now < expires_at:
      return reachable, detail
    _LP_ENDPOINT_CACHE.pop(key, None)
    return None


def _cache_put(
    key: tuple[str, int],
    reachable: bool,
    ttl_s: float,
    now: float,
    detail: str = "",
) -> None:
  """Stores a bounded TTL cache entry for a probed `(host_lower, port)` pair."""
  if ttl_s <= 0:
    return
  with _LP_CACHE_LOCK:
    if len(_LP_ENDPOINT_CACHE) >= _LP_MAX_CACHE_ENTRIES:
      # Evict expired entries first, then oldest entry if still full.
      expired = [k for k, v in _LP_ENDPOINT_CACHE.items() if now >= v[1]]
      for k in expired:
        _LP_ENDPOINT_CACHE.pop(k, None)
      if len(_LP_ENDPOINT_CACHE) >= _LP_MAX_CACHE_ENTRIES:
        oldest_key = min(
            _LP_ENDPOINT_CACHE.items(), key=lambda item: item[1][1]
        )[0]
        _LP_ENDPOINT_CACHE.pop(oldest_key, None)
    _LP_ENDPOINT_CACHE[key] = (bool(reachable), now + float(ttl_s), detail)


def _default_tcp_probe(host: str, port: int, timeout_s: float) -> bool:
  """Performs a single bounded TCP connect probe via `socket.create_connection`."""
  try:
    with socket.create_connection(
        (host, int(port)), timeout=max(0.05, float(timeout_s))
    ):
      return True
  except OSError:
    return False


def _default_remediation_for_suite(suite: str, checked: Sequence[str]) -> str:
  """Returns concise, vendor-accurate remediation text with zero corp literals."""
  norm = str(suite or "").strip().lower()
  hint = _LP_SUITE_REMEDIATION_HINTS.get(norm)
  if hint is None:
    for prefix, text in _LP_SUITE_REMEDIATION_HINTS.items():
      if norm.startswith(prefix):
        hint = text
        break
  endpoints_str = ", ".join(checked) if checked else "(none)"
  if hint:
    return f"{hint} Unreachable endpoint(s): {endpoints_str}."
  return (
      "Verify VPN / network connectivity to the configured license server(s):"
      f" {endpoints_str}."
  )


def build_license_unreachable_payload(
    suite: str,
    checked_endpoints: Sequence[str | tuple[str, int]],
    *,
    elapsed_ms: float = 0.0,
    remediation: str = "",
    status: str = "error",
    cache_hit: bool = False,
    probe_results: Mapping[str, bool] | None = None,
    timed_out: bool = False,
    extra_fields: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
  """Builds the canonical structured payload when all license servers fail.

  Args:
    suite: Canonical suite name (e.g. `"allegro"`, `"creo"`, `"solidworks"`).
    checked_endpoints: Probed endpoints as `"host:port"` strings or `(host,
      port)` tuples.
    elapsed_ms: Total preflight elapsed time in milliseconds.
    remediation: Optional caller-supplied remediation message (uses concise
      vendor-accurate default guidance when empty).
    status: Top-level status field (defaults to `"error"`; CAE adapters may pass
      `"capability_unavailable"`).
    cache_hit: True when served from the negative TTL cache.
    probe_results: Optional mapping of `"host:port"` -> reachability bool.
    timed_out: True when the wall-clock deadline expired before all probes
      completed.
    extra_fields: Optional extra keys merged into the returned dictionary
      without overwriting core error contract fields.

  Returns:
    Structured dictionary with `status`, `ok=False`, `reachable=False`,
    `error_code="license_unreachable"`, `suite`, `checked_endpoints`,
    `elapsed_ms`, `error`, and `remediation`.
  """
  formatted: list[str] = []
  seen: set[str] = set()
  for ep in checked_endpoints:
    if isinstance(ep, (tuple, list)) and len(ep) == 2:
      ep_str = _format_endpoint(str(ep[0]), int(ep[1]))
    else:
      ep_str = str(ep or "").strip()
    if ep_str and ep_str not in seen:
      seen.add(ep_str)
      formatted.append(ep_str)

  clean_suite = str(suite or "").strip() or "cad"
  eff_remediation = (
      str(remediation).strip()
      if str(remediation or "").strip()
      else _default_remediation_for_suite(clean_suite, formatted)
  )
  elapsed_val = round(max(0.0, float(elapsed_ms)), 2)
  ep_desc = ", ".join(formatted) if formatted else "configured license server"
  error_msg = (
      f"License server(s) for `{clean_suite}` ({ep_desc}) were unreachable via"
      f" TCP within {elapsed_val:.0f}ms; aborted launch before checkout hang."
  )
  payload: dict[str, Any] = {
      "status": str(status or "error"),
      "ok": False,
      "reachable": False,
      "error_code": ERROR_CODE_LICENSE_UNREACHABLE,
      "suite": clean_suite,
      "checked_endpoints": formatted,
      "license_endpoints_checked": list(formatted),
      "elapsed_ms": elapsed_val,
      "cache_hit": bool(cache_hit),
      "timed_out": bool(timed_out),
      "error": error_msg,
      "remediation": eff_remediation,
  }
  if probe_results is not None:
    payload["probe_results"] = dict(probe_results)
  if extra_fields:
    for k, v in extra_fields.items():
      payload.setdefault(k, v)
  return payload


def check_license_endpoints_reachable(
    endpoints: Sequence[tuple[str, int]],
    *,
    suite: str = "",
    timeout_s: float = DEFAULT_PREFLIGHT_TIMEOUT_S,
    positive_ttl_s: float = DEFAULT_POSITIVE_CACHE_TTL_S,
    negative_ttl_s: float = DEFAULT_NEGATIVE_CACHE_TTL_S,
    max_workers: int = DEFAULT_MAX_WORKERS,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    skip_if_live_session: bool = True,
    has_live_session: bool = False,
    has_nodelocked_or_local_file: bool = False,
    skip_env_var: str = "",
    remediation: str = "",
    status_on_failure: str = "error",
    env: Mapping[str, str] | None = None,
    probe_fn: Callable[[str, int, float], bool] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
  """Probes TCP license endpoints in parallel with TTL cache & deadline cap.

  Fail-open invariants (returns `{"status": "skipped", "ok": True,
  "reachable": True, "skipped_reason": ...}` in 0ms):
    1. `skip_if_live_session=True` and `has_live_session=True`.
    2. `GEMCAD_SKIP_LICENSE_PREFLIGHT` (or `skip_env_var`) is truthy.
    3. `TEST_TMPDIR` is set and `allow_in_tests=False` (unless
       `GEMCAD_FORCE_LICENSE_PREFLIGHT` is truthy).
    4. `has_nodelocked_or_local_file=True` (standalone local license).
    5. `endpoints` contains no valid `(host, port)` pairs.

  When probing:
    - Returns immediately in 0ms on a warm positive TTL cache hit for ANY
      endpoint.
    - Probes uncached endpoints concurrently with bounded daemon worker threads
      and returns IMMEDIATELY as soon as the FIRST endpoint accepts TCP
      connect (never waiting for dead peer/triad servers).
    - Enforces a strict wall-clock deadline cap (`timeout_s`) so hung OS DNS
      never blocks past `timeout_s`.
    - Fails fast with `build_license_unreachable_payload` ONLY when ALL
      configured endpoints fail TCP connect within `timeout_s`.

  Args:
    endpoints: Sequence of `(host, port)` tuples to probe.
    suite: Canonical suite name for telemetry and error messages.
    timeout_s: Overall wall-clock deadline and per-socket connect timeout (s).
    positive_ttl_s: Cache TTL for reachable endpoints (seconds, default 45s).
    negative_ttl_s: Cache TTL for unreachable endpoints (seconds, default 3s).
    max_workers: Upper bound on concurrent probe worker threads.
    force_refresh: Bypass TTL cache and run fresh probes.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    skip_if_live_session: Honor `has_live_session` fail-open bypass.
    has_live_session: Caller indicates an attached live CAD session already
      holds a valid seat.
    has_nodelocked_or_local_file: Caller indicates a nodelocked local license
      file exists.
    skip_env_var: Optional suite-specific escape-hatch env var name.
    remediation: Optional custom remediation string on failure.
    status_on_failure: Status field in error payload (`"error"` or
      `"capability_unavailable"`).
    env: Optional environment mapping (defaults to `os.environ`).
    probe_fn: Optional injectable `(host, port, timeout_s) -> bool` probe.
    now_fn: Optional injectable monotonic clock for deterministic TTL tests.

  Returns:
    Structured dict with `status` (`"ok"`, `"skipped"`, or `status_on_failure`),
    `ok`, `reachable`, `suite`, `checked_endpoints`, `elapsed_ms`, `cache_hit`,
    and on failure `error_code="license_unreachable"`, `error`, `remediation`.
  """
  eff_env = os.environ if env is None else env
  clean_suite = str(suite or "").strip() or "cad"
  norm_endpoints = _normalize_endpoints(endpoints)
  formatted_all = [_format_endpoint(h, p) for h, p in norm_endpoints]

  def _skipped(reason: str) -> dict[str, Any]:
    return {
        "status": "skipped",
        "ok": True,
        "reachable": True,
        "suite": clean_suite,
        "skipped_reason": reason,
        "checked_endpoints": formatted_all,
        "elapsed_ms": 0.0,
        "cache_hit": False,
    }

  if skip_if_live_session and has_live_session:
    return _skipped("live_session_active")
  if _is_truthy_env(eff_env.get(GLOBAL_SKIP_ENV_VAR)) or (
      skip_env_var and _is_truthy_env(eff_env.get(skip_env_var))
  ):
    return _skipped("skip_env_var")
  if (
      str(eff_env.get("TEST_TMPDIR") or "").strip()
      and not allow_in_tests
      and not _is_truthy_env(eff_env.get(GLOBAL_FORCE_ENV_VAR))
  ):
    return _skipped("test_tmpdir")
  if has_nodelocked_or_local_file:
    return _skipped("nodelocked_or_local_license")
  if not norm_endpoints:
    return _skipped("no_remote_endpoints")

  clock = now_fn or time.monotonic
  eff_timeout = max(0.05, min(10.0, float(timeout_s)))
  eff_pos_ttl = max(0.0, float(positive_ttl_s))
  eff_neg_ttl = max(0.0, float(negative_ttl_s))
  probe_callable = probe_fn or _default_tcp_probe

  wall_start = time.monotonic()
  cache_now = clock()
  probe_results: dict[str, bool] = {}
  to_probe: list[tuple[str, int]] = []

  if not force_refresh:
    for host, port in norm_endpoints:
      ep_str = _format_endpoint(host, port)
      hit = _cache_get((host.lower(), port), cache_now)
      if hit is not None:
        cached_ok, _ = hit
        probe_results[ep_str] = cached_ok
        if cached_ok:
          elapsed_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
          return {
              "status": "ok",
              "ok": True,
              "reachable": True,
              "suite": clean_suite,
              "reachable_endpoint": ep_str,
              "checked_endpoints": formatted_all,
              "elapsed_ms": elapsed_ms,
              "cache_hit": True,
              "probe_results": probe_results,
          }
      else:
        to_probe.append((host, port))
    if not to_probe:
      elapsed_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
      return build_license_unreachable_payload(
          clean_suite,
          formatted_all,
          elapsed_ms=elapsed_ms,
          remediation=remediation,
          status=status_on_failure,
          cache_hit=True,
          probe_results=probe_results,
          timed_out=False,
      )
  else:
    to_probe = list(norm_endpoints)

  # Bounded daemon worker threads with a Condition so:
  #   1. First reachable server wakes main thread immediately (<1ms).
  #   2. Hard wall-clock deadline bounds even hung OS DNS calls.
  #   3. Daemon threads never block short-lived script exit (`atexit`).
  wall_deadline = wall_start + eff_timeout
  work_q: queue.Queue[tuple[str, int]] = queue.Queue()
  for ep in to_probe:
    work_q.put(ep)

  cond = threading.Condition()
  state: dict[str, Any] = {
      "first_reachable": None,
      "pending": len(to_probe),
      "stop": False,
      "timed_out": False,
  }

  def _worker() -> None:
    while True:
      with cond:
        if state["stop"] or state["first_reachable"] is not None:
          return
      try:
        host, port = work_q.get_nowait()
      except queue.Empty:
        return
      remaining = wall_deadline - time.monotonic()
      if remaining <= 0:
        with cond:
          state["timed_out"] = True
          state["stop"] = True
          state["pending"] = 0
          cond.notify_all()
        return
      ep_str = _format_endpoint(host, port)
      ok = False
      err_detail = ""
      try:
        ok = bool(probe_callable(host, port, max(0.05, remaining)))
      except Exception as exc:  # pylint: disable=broad-exception-caught
        ok = False
        err_detail = f"{type(exc).__name__}: {exc}"

      with cond:
        if state["stop"] or state["timed_out"]:
          return
        now_val = clock()
        if ok:
          _cache_put((host.lower(), port), True, eff_pos_ttl, now_val)
        else:
          _cache_put(
              (host.lower(), port), False, eff_neg_ttl, now_val, err_detail
          )
        probe_results[ep_str] = ok
        state["pending"] -= 1
        if ok and state["first_reachable"] is None:
          state["first_reachable"] = ep_str
          state["stop"] = True
          cond.notify_all()
          return
        if state["pending"] <= 0:
          cond.notify_all()

  worker_count = min(max(1, int(max_workers)), len(to_probe))
  for idx in range(worker_count):
    threading.Thread(
        target=_worker,
        name=f"gemcad-lic-probe-{idx}",
        daemon=True,
    ).start()

  with cond:
    while state["first_reachable"] is None and state["pending"] > 0:
      remaining = wall_deadline - time.monotonic()
      if remaining <= 0:
        state["timed_out"] = True
        state["stop"] = True
        break
      cond.wait(timeout=remaining)
    first_up = state["first_reachable"]
    timed_out = bool(state["timed_out"])
    results_snapshot = dict(probe_results)

  elapsed_ms = round((time.monotonic() - wall_start) * 1000.0, 2)
  if first_up is not None:
    return {
        "status": "ok",
        "ok": True,
        "reachable": True,
        "suite": clean_suite,
        "reachable_endpoint": first_up,
        "checked_endpoints": formatted_all,
        "elapsed_ms": elapsed_ms,
        "cache_hit": False,
        "probe_results": results_snapshot,
    }

  # Record results and negative cache for endpoints skipped/blocked at deadline.
  if timed_out:
    done_clock = clock()
    for host, port in to_probe:
      ep_str = _format_endpoint(host, port)
      if ep_str not in results_snapshot:
        results_snapshot[ep_str] = False
        if eff_neg_ttl > 0:
          _cache_put(
              (host.lower(), port), False, eff_neg_ttl, done_clock, "timeout"
          )

  return build_license_unreachable_payload(
      clean_suite,
      formatted_all,
      elapsed_ms=elapsed_ms,
      remediation=remediation,
      status=status_on_failure,
      cache_hit=False,
      probe_results=results_snapshot,
      timed_out=timed_out,
  )


def check_license_preflight(
    spec: LicensePreflightSpec,
    *,
    env: Mapping[str, str] | None = None,
    is_windows: bool | None = None,
    read_files: bool = True,
    read_registry_fn: Callable[[str, str, str], str | None] | None = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    skip_if_live_session: bool = True,
    has_live_session: bool = False,
    remediation: str = "",
    status_on_failure: str = "error",
    probe_fn: Callable[[str, int, float], bool] | None = None,
    now_fn: Callable[[], float] | None = None,
) -> dict[str, Any]:
  """End-to-end discovery + fail-fast TCP reachability check for a suite."""
  discovered = discover_license_endpoints(
      spec=spec,
      env=env,
      is_windows=is_windows,
      read_files=read_files,
      read_registry_fn=read_registry_fn,
  )
  result = check_license_endpoints_reachable(
      discovered.endpoints,
      suite=spec.suite,
      timeout_s=spec.timeout_s,
      positive_ttl_s=spec.positive_ttl_s,
      negative_ttl_s=spec.negative_ttl_s,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      skip_if_live_session=skip_if_live_session,
      has_live_session=has_live_session,
      has_nodelocked_or_local_file=discovered.has_nodelocked_or_local_file,
      skip_env_var=spec.skip_env_var,
      remediation=remediation or spec.remediation_hint,
      status_on_failure=status_on_failure,
      env=env,
      probe_fn=probe_fn,
      now_fn=now_fn,
  )
  result["sources"] = list(discovered.sources)
  result["used_defaults"] = discovered.used_defaults
  return result


@functools.lru_cache(maxsize=1)
def get_license_preflight_preamble_source() -> str:
  """Returns this module's UTF-8 source text for `script_loader` preambles."""
  mod_file = globals().get("__file__")
  if not mod_file:
    return ""
  return pathlib.Path(mod_file).read_text(encoding="utf-8")
