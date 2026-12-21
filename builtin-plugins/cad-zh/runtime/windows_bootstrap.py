"""External-safe pure-stdlib configuration & local/SSH bootstrap (Layer 0/1).

Replaces corporate remote-relay bootstrap in the external Antigravity
Marketplace archive (`cad.zip`) with clean local Windows loopback and standard
OpenSSH (`~/.ssh/config`) configuration persisted strictly under
`${GEMCAD_DATA_DIR}` (never inside `${PLUGIN_ROOT}`).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import importlib
import importlib.util
import ipaddress
import json
import ntpath
import os
import pathlib
import re
import shutil
import site
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
import urllib.error
import urllib.request

import solidcraft_bridge
import transport_backends
import gemcad_uplink

DEFAULT_LOCAL_BASE_PORT = 18766
DEFAULT_REMOTE_BASE_PORT = 8766
BENCHMARK_DEFAULT_HOST = ""
BENCHMARK_SSH_SOCKET = ""
_STATIC_PROBE_TTL_S = 60.0
_USER_CLOUDTOPS_CACHE: dict[str, Any] = {}
_CLOUDTOP_NAME_HINT_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_URL_PREFIX_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*://")
_SSH_NOISE_LINE_TOKENS: tuple[str, ...] = (
    "warning: permanently added",
    "pseudo-terminal will not be allocated",
    "connection is not using a post-quantum key exchange algorithm",
    'this session may be vulnerable to "store now, decrypt later" attacks',
    "the server may need to be upgraded. see https://openssh.com/pq.html",
)
_CREDENTIAL_KEYS_PATTERN = (
    r"(?:password|passphrase|passwd|token|secret|api[_-]?key)"
)
_SSH_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?"
            r"(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|\Z)",
            re.DOTALL,
        ),
        "<redacted private key>",
    ),
    (
        re.compile(
            r"(?<![a-zA-Z0-9+.-])([a-zA-Z][a-zA-Z0-9+.-]{0,15}://)[^\s/]+@"
        ),
        r"\1<redacted>@",
    ),
    (
        re.compile(
            r"(?i)\b((?:proxy-)?authorization[ \t]*:[ \t]*[a-z0-9._-]+)"
            r"[ \t]+(?!(?:(?:proxy-)?authorization[ \t]*:[ \t]*[a-z0-9._-]+"
            r"[ \t]+\S|bearer\b[ \t]+\S|"
            f"{_CREDENTIAL_KEYS_PATTERN}"
            r"\b[ \t]*[:=][ \t]*\S))\S+"
        ),
        r"\1 <redacted>",
    ),
    (re.compile(r"(?i)\b(bearer)[ \t]+\S+"), r"\1 <redacted>"),
    (
        re.compile(
            rf"(?i)\b({_CREDENTIAL_KEYS_PATTERN})"
            r"([ \t]*[:=][ \t]*)(?:\"[^\n\"]*\"|'[^\n']*'|\S+)"
        ),
        r"\1\2<redacted>",
    ),
    (
        re.compile(
            r"(?i)(?<![\w.+-])[\w.+-]+@"
            r"(?!(?:openssh\.com|libssh\.org)\b)"
            r"(?=[a-z0-9\[])"
        ),
        "<user>@",
    ),
    (re.compile(r"(?i)([/\\](?:home|users)[/\\])[^/\\\s\"']+"), r"\1<user>"),
)
_MAX_HOST_SELECTOR_LEN = 253
_HOST_SELECTOR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_IP_LITERAL_CHARS_RE = re.compile(r"^[0-9A-Fa-f:.\[\]]+\Z")
_ALLOWED_EXTERNAL_BACKENDS: frozenset[str] = frozenset({"local", "windows"})

CANONICAL_SUITE_PORT_FORWARDS: dict[str, tuple[tuple[int, int], ...]] = {
    "solidworks": (
        (18766, 8766),
        (18767, 8767),
        (18768, 8768),
        (18769, 8769),
    ),
    "nx": (
        (18776, 8776),
        (18777, 8777),
        (18778, 8778),
        (18779, 8779),
    ),
    "allegro": (
        (18786, 8786),
        (18787, 8787),
        (18788, 8788),
        (18789, 8789),
    ),
    "creo": (
        (18796, 8796),
        (18797, 8797),
        (18798, 8798),
        (18799, 8799),
    ),
    "autodesk": (
        (18816, 8816),
        (18817, 8817),
        (18818, 8818),
        (18819, 8819),
    ),
    "catia": (
        (19850, 9850),
        (19851, 9851),
        (19852, 9852),
        (19853, 9853),
    ),
    "fusion_mcp": ((27182, 27182),),
}


@dataclasses.dataclass
class GemCadConfig:
  """External-clean CAD plugin configuration stored under `${PLUGIN_DATA}`."""

  windows_host: str = ""
  ssh_control_socket: str = ""
  default_backend: str = dataclasses.field(
      default_factory=lambda: "windows" if os.name == "nt" else "local"
  )
  num_workers: int = 2
  local_base_port: int = DEFAULT_LOCAL_BASE_PORT
  remote_base_port: int = DEFAULT_REMOTE_BASE_PORT
  config_path: str = ""
  configured: bool = False
  auto_detected_source: str = ""
  is_local_windows: bool = dataclasses.field(
      default_factory=lambda: os.name == "nt"
  )
  windows_hosts: dict[str, dict[str, Any]] = dataclasses.field(
      default_factory=dict
  )
  active_windows_host_alias: str = ""

  @property
  def cloudtop_ports(self) -> tuple[int, ...]:
    count = max(1, min(8, int(self.num_workers)))
    return tuple(self.local_base_port + idx for idx in range(count))

  def to_dict(
      self, *, cloudtop_ports: Sequence[int] | None = None
  ) -> dict[str, Any]:
    eff_ports = (
        tuple(int(p) for p in cloudtop_ports)
        if cloudtop_ports
        else self.cloudtop_ports
    )
    eff_base_port = int(eff_ports[0]) if eff_ports else self.local_base_port
    return {
        "windows_host": self.windows_host,
        "ssh_control_socket": self.ssh_control_socket,
        "default_backend": self.default_backend,
        "num_workers": self.num_workers,
        "local_base_port": eff_base_port,
        "remote_base_port": self.remote_base_port,
        "cloudtop_ports": list(eff_ports),
        "config_path": self.config_path,
        "configured": self.configured,
        "auto_detected_source": self.auto_detected_source,
        "is_local_windows": self.is_local_windows,
        "windows_hosts": {k: dict(v) for k, v in self.windows_hosts.items()},
        "active_windows_host_alias": self.active_windows_host_alias,
    }


def resolve_config_path(
    explicit_config_path: str | None = None,
) -> pathlib.Path:
  """Resolves config path strictly under `${GEMCAD_DATA_DIR}` / user config."""
  if explicit_config_path:
    return pathlib.Path(explicit_config_path).expanduser()
  data_dir = (
      os.environ.get("GEMCAD_DATA_DIR", "").strip()
      or os.environ.get("ANTIGRAVITY_PLUGIN_DATA", "").strip()
      or os.environ.get("PLUGIN_DATA", "").strip()
  )
  if data_dir:
    return pathlib.Path(data_dir).expanduser() / "cad_config.json"
  return pathlib.Path.home() / ".config" / "antigravity_cad" / "cad_config.json"


def normalize_windows_host(raw: str) -> str:
  return (raw or "").strip()


def load_gemcad_config(
    explicit_config_path: str | None = None,
    *,
    allow_benchmark_autodetect: bool = False,
    **kwargs: Any,
) -> GemCadConfig:
  """Loads the GemCAD configuration from disk.

  Args:
    explicit_config_path: Optional override path for `cad_config.json`.
    allow_benchmark_autodetect: Unused compatibility flag in external mode.
    **kwargs: Ignored compatibility keyword arguments.

  Returns:
    Loaded `GemCadConfig` instance populated with defaults if absent.
  """
  del allow_benchmark_autodetect, kwargs
  path = resolve_config_path(explicit_config_path)
  cfg = GemCadConfig(config_path=str(path))
  if path.is_file():
    try:
      raw = json.loads(path.read_text(encoding="utf-8"))
      if isinstance(raw, Mapping):
        raw_backend = str(raw.get("default_backend") or "").strip().lower()
        if raw_backend in _ALLOWED_EXTERNAL_BACKENDS:
          cfg.default_backend = raw_backend
        elif raw_backend == "opensource":
          cfg.default_backend = "local"
        else:
          cfg.default_backend = "windows" if os.name == "nt" else "local"
        raw_win_host = normalize_windows_host(
            str(raw.get("windows_host") or "")
        )
        if raw_win_host:
          try:
            cfg.windows_host = _validate_host_selector(raw_win_host)
          except ValueError:
            cfg.windows_host = ""
        else:
          cfg.windows_host = ""
        cfg.ssh_control_socket = str(raw.get("ssh_control_socket") or "")
        cfg.num_workers = int(raw.get("num_workers") or 2)
        cfg.local_base_port = int(
            raw.get("local_base_port") or DEFAULT_LOCAL_BASE_PORT
        )
        cfg.remote_base_port = int(
            raw.get("remote_base_port") or DEFAULT_REMOTE_BASE_PORT
        )
        cfg.configured = bool(raw.get("configured", bool(cfg.windows_host)))
        cfg.auto_detected_source = str(raw.get("auto_detected_source") or "")
        cfg.is_local_windows = bool(
            raw.get("is_local_windows", os.name == "nt")
        )
        cfg.windows_hosts, cfg.active_windows_host_alias = (
            parse_windows_hosts_from_dict(raw)
        )
    except (OSError, ValueError, TypeError):
      pass
  return cfg


_CONFIG_REPLACE_RETRY_DELAYS_S = (0.02, 0.05, 0.1, 0.2)


def save_gemcad_config(
    cfg: GemCadConfig | Mapping[str, Any],
    explicit_config_path: str | None = None,
) -> pathlib.Path:
  path = resolve_config_path(explicit_config_path)
  path.parent.mkdir(parents=True, exist_ok=True)
  data = cfg.to_dict() if isinstance(cfg, GemCadConfig) else dict(cfg)
  data["config_path"] = str(path)
  payload_text = json.dumps(data, indent=2) + "\n"
  tmp_path: pathlib.Path | None = None
  try:
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.stem}.",
        suffix=".tmp",
        delete=False,
    ) as fh:
      tmp_path = pathlib.Path(fh.name)
      fh.write(payload_text)
      fh.flush()
    for attempt in range(len(_CONFIG_REPLACE_RETRY_DELAYS_S) + 1):
      try:
        os.replace(tmp_path, path)
        tmp_path = None
        break
      except PermissionError:
        if attempt >= len(_CONFIG_REPLACE_RETRY_DELAYS_S):
          raise
        time.sleep(_CONFIG_REPLACE_RETRY_DELAYS_S[attempt])
  finally:
    if tmp_path is not None:
      try:
        tmp_path.unlink(missing_ok=True)
      except OSError:
        pass
  return path


def sanitize_ssh_error_detail(raw: str) -> str:
  """Condenses SSH stderr into one short line with secrets and users redacted.

  Drops OpenSSH noise lines (including post-quantum key-exchange banners),
  redacts private key blocks, URL userinfo, Authorization headers,
  `password=`-style credentials, `user@host` usernames, and home-directory
  usernames, then keeps at most the first three remaining lines.

  Args:
    raw: Raw SSH stderr/stdout text.

  Returns:
    Redacted single-line summary of at most 260 characters.
  """
  text = str(raw or "")
  for pattern, replacement in _SSH_REDACTIONS:
    text = pattern.sub(replacement, text)
  lines = []
  for line in text.splitlines():
    clean = line.strip()
    if not clean:
      continue
    low = clean.lower()
    if any(tok in low for tok in _SSH_NOISE_LINE_TOKENS):
      continue
    lines.append(clean)
  return " | ".join(lines[:3])[:260]


def _parse_ip_literal(value: str) -> str:
  """Returns the canonical IP string if `value` is an IP literal, else `""`."""
  cand = (value or "").strip()
  if cand.startswith("["):
    if not cand.endswith("]"):
      return ""
    cand = cand[1:-1]
  if "%" in cand:
    return ""
  try:
    return str(ipaddress.ip_address(cand))
  except ValueError:
    return ""


def _extract_human_ldap(raw: str = "") -> str:
  return (
      raw or os.environ.get("USER") or os.environ.get("USERNAME") or ""
  ).strip()


def _extract_uplink_v2_creo_preflight(
    *args: Any, **kwargs: Any
) -> dict[str, Any]:
  del args, kwargs
  return {}


def _is_authorized_benchmark_socket_for_user(*args: Any, **kwargs: Any) -> bool:
  del args, kwargs
  return False


def _is_jpm_w_allowed_for_user(*args: Any, **kwargs: Any) -> bool:
  del args, kwargs
  return False


def _list_user_cloudtop_instances(
    *args: Any, **kwargs: Any
) -> tuple[str, list[dict[str, str]]]:
  del args, kwargs
  return "", []


def _list_windows_hosts_from_ssh_config() -> list[str]:
  """Lists concrete non-wildcard host aliases from `~/.ssh/config`.

  Returns:
    Ordered list of host alias names found in the user's SSH config file.
  """
  ssh_cfg = pathlib.Path.home() / ".ssh" / "config"
  if not ssh_cfg.is_file():
    return []
  hosts: list[str] = []
  try:
    for line in ssh_cfg.read_text(
        encoding="utf-8", errors="replace"
    ).splitlines():
      stripped = line.strip()
      if stripped.lower().startswith("host "):
        for tok in stripped.split()[1:]:
          if "*" not in tok and "?" not in tok and tok not in hosts:
            hosts.append(tok)
  except OSError:
    pass
  return hosts


def parse_windows_hosts_from_dict(
    raw: Mapping[str, Any], *args: Any, **kwargs: Any
) -> tuple[dict[str, dict[str, Any]], str]:
  """Extracts validated `windows_hosts` and active alias from a config dict."""
  del args, kwargs
  items = raw.get("windows_hosts")
  hosts: dict[str, dict[str, Any]] = {}
  if isinstance(items, Mapping):
    for raw_alias, raw_entry in items.items():
      if not isinstance(raw_entry, Mapping):
        continue
      try:
        alias = _validate_host_selector(str(raw_alias))
        hosts[alias] = _normalize_host_entry(alias, raw_entry)
      except ValueError:
        continue
  raw_active = str(raw.get("active_windows_host_alias") or "")
  if raw_active:
    try:
      active = _validate_host_selector(raw_active)
    except ValueError:
      active = ""
  else:
    active = ""
  if active and active not in hosts:
    active = ""
  return hosts, active


def list_windows_hosts(
    cfg: GemCadConfig | str | None = None,
) -> list[dict[str, Any]]:
  """Returns configured Windows host entries with the active host first.

  Args:
    cfg: Optional `GemCadConfig`, config file path string, or None to load the
      default config.

  Returns:
    List of host configuration dictionaries with `alias`, `host`,
    `windows_host`, and `active` keys, sorted active-first then by alias.
  """
  eff_cfg = cfg if isinstance(cfg, GemCadConfig) else load_gemcad_config(cfg)
  if eff_cfg.windows_hosts:
    entries: list[dict[str, Any]] = []
    for alias, raw_entry in eff_cfg.windows_hosts.items():
      host = _entry_host(alias, raw_entry)
      entries.append({
          **dict(raw_entry),
          "alias": alias,
          "host": host,
          "windows_host": host,
          "active": alias == eff_cfg.active_windows_host_alias,
      })
    entries.sort(key=lambda item: (0 if item["active"] else 1, item["alias"]))
    return entries
  if eff_cfg.windows_host:
    return [{
        "alias": "default",
        "host": eff_cfg.windows_host,
        "windows_host": eff_cfg.windows_host,
        "active": True,
    }]
  return []


def _safe_gethostname() -> str:
  """Returns the local hostname or empty string if OS lookup fails."""
  try:
    return (socket.gethostname() or "").strip()
  except OSError:
    return ""


def _host_dedupe_key(host: str) -> str:
  """Returns a case-insensitive shortname key for workstation deduplication."""
  norm = normalize_windows_host(host).lower().rstrip(".")
  if not norm:
    return ""
  if ip_literal := _parse_ip_literal(norm):
    return ip_literal
  return norm.split(".", 1)[0]


def list_available_workstations(
    explicit_config_path: str | None = None,
    *,
    current_client_host: str = "",
    os_name: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
  """Lists local and configured CAD workstations with default selection.

  Args:
    explicit_config_path: Optional override path for `cad_config.json`.
    current_client_host: Optional caller-provided hostname for the current host.
    os_name: Optional `os.name` override for testing.
    **kwargs: Ignored compatibility keyword arguments (e.g., `probe_cloudtop`).

  Returns:
    Dictionary matching the workstation discovery contract expected by desktop
    CAD adapters (`available_workstations`, `default_workstation`, plus legacy
    `local_windows`, `configured_hosts`, `ssh_config_hosts`, and `candidates`).
  """
  del kwargs
  cfg = load_gemcad_config(explicit_config_path)
  configured_hosts = list_windows_hosts(cfg)
  ssh_config_hosts = _list_windows_hosts_from_ssh_config()
  eff_os = os.name if os_name is None else os_name
  is_local_win = eff_os == "nt"

  raw_current = (
      current_client_host.strip()
      or os.environ.get("GEMCAD_CURRENT_WORKSTATION", "").strip()
  )
  if not raw_current and is_local_win:
    raw_current = (
        _safe_gethostname()
        or os.environ.get("COMPUTERNAME", "").strip()
        or "localhost"
    )
  current_ws = normalize_windows_host(raw_current)
  cfg_host = normalize_windows_host(cfg.windows_host)

  by_host: dict[str, dict[str, Any]] = {}

  def _upsert(
      raw_host: str,
      *,
      state: str = "UNKNOWN",
      is_current_machine: bool = False,
      is_configured: bool = False,
      source: str = "discovered",
  ) -> None:
    norm = normalize_windows_host(raw_host)
    dedupe_key = _host_dedupe_key(norm)
    if not dedupe_key:
      return
    existing = by_host.get(dedupe_key)
    if existing is None:
      by_host[dedupe_key] = {
          "hostname": norm,
          "short_name": norm.split(".", 1)[0],
          "family": "WINDOWS",
          "state": state,
          "is_current_machine": bool(is_current_machine),
          "is_configured": bool(is_configured),
          "ssh_connected": False,
          "source": source,
      }
      return
    if "." in norm and "." not in str(existing["hostname"]):
      existing["hostname"] = norm
    if state and existing["state"] in ("", "UNKNOWN"):
      existing["state"] = state
    if is_current_machine:
      existing["is_current_machine"] = True
    if is_configured:
      existing["is_configured"] = True

  if is_local_win and current_ws:
    _upsert(
        current_ws,
        state="RUNNING",
        is_current_machine=True,
        is_configured=(
            bool(cfg_host) and is_same_windows_machine(cfg_host, os_name=eff_os)
        ),
        source="local_windows",
    )
  if cfg_host:
    is_cfg_local = is_local_win and is_same_windows_machine(
        cfg_host, os_name=eff_os
    )
    _upsert(
        cfg_host,
        state="RUNNING" if is_cfg_local else "UNKNOWN",
        is_current_machine=is_cfg_local,
        is_configured=True,
        source=cfg.auto_detected_source or "gemcad_config",
    )
  for entry in configured_hosts:
    entry_host = str(
        entry.get("host")
        or entry.get("windows_host")
        or entry.get("alias")
        or ""
    )
    if entry_host:
      _upsert(entry_host, is_configured=True, source="gemcad_config")
  for ssh_host in ssh_config_hosts:
    _upsert(ssh_host, source="ssh_config")

  default_key = ""
  if is_local_win and current_ws:
    default_key = _host_dedupe_key(current_ws)
  elif cfg_host:
    default_key = _host_dedupe_key(cfg_host)
  elif by_host:
    default_key = next(iter(by_host))

  default_ws = (
      str(by_host[default_key]["hostname"])
      if default_key and default_key in by_host
      else (current_ws or cfg_host)
  )

  workstations: list[dict[str, Any]] = []
  for host_key, meta in by_host.items():
    is_default = host_key == default_key
    meta["is_default"] = is_default
    tags: list[str] = []
    if meta.get("is_current_machine"):
      tags.append("Current Workstation")
    else:
      tags.append("Windows Workstation")
    if is_default:
      tags.append("Default")
    if meta.get("state") and meta["state"] != "UNKNOWN":
      tags.append(str(meta["state"]))
    meta["label"] = f"{meta['hostname']} ({' · '.join(tags)})"
    workstations.append(meta)

  workstations.sort(
      key=lambda item: (
          0 if item.get("is_default") else 1,
          0 if item.get("is_current_machine") else 1,
          0 if item.get("is_configured") else 1,
          str(item.get("hostname") or ""),
      )
  )

  return {
      "local_windows": is_local_win,
      "configured_hosts": configured_hosts,
      "ssh_config_hosts": ssh_config_hosts,
      "candidates": [str(item["hostname"]) for item in workstations],
      "available_workstations": workstations,
      "default_workstation": default_ws,
      "current_workstation": current_ws or default_ws,
      "current_client_host": current_ws,
      "configured_workstation": cfg_host,
  }


def _entry_host(alias: str, entry: Mapping[str, Any]) -> str:
  """Returns the hostname stored in a `windows_hosts` entry (alias fallback)."""
  for key in ("host", "windows_host"):
    value = normalize_windows_host(str(entry.get(key) or ""))
    if value:
      return value
  return normalize_windows_host(alias)


def _normalize_host_entry(
    alias: str, entry: Mapping[str, Any]
) -> dict[str, Any]:
  """Copies a `windows_hosts` entry with a validated canonical `host`."""
  host = _validate_host_selector(_entry_host(alias, entry))
  normalized = dict(entry)
  normalized["host"] = host
  if "windows_host" in normalized:
    normalized["windows_host"] = host
  return normalized


def _validate_host_selector(selector: str) -> str:
  """Returns normalized `selector` (or canonical IP) if safe, else raises."""
  target = normalize_windows_host(selector)
  if not target or len(target) > _MAX_HOST_SELECTOR_LEN:
    raise ValueError(f"Invalid Windows host or alias: {selector!r}.")
  if _IP_LITERAL_CHARS_RE.fullmatch(target):
    if canonical_ip := _parse_ip_literal(target):
      return canonical_ip
  if _HOST_SELECTOR_RE.fullmatch(target):
    return target
  raise ValueError(f"Invalid Windows host or alias: {selector!r}.")


def _ensure_legacy_host_migrated(cfg: GemCadConfig) -> None:
  """Migrates a valid legacy `windows_host` into `windows_hosts['default']`."""
  if not cfg.windows_hosts and cfg.windows_host:
    try:
      host = _validate_host_selector(cfg.windows_host)
    except ValueError:
      return
    cfg.windows_hosts = {"default": {"host": host}}
    cfg.active_windows_host_alias = "default"


def _resolve_host_alias(cfg: GemCadConfig, target: str) -> str | None:
  """Returns the registered alias matching a validated `target`, or `None`.

  Matches an exact alias first, then a case-insensitive alias, full hostname,
  or canonical IP literal, and finally a unique shortname when `target` is
  neither an FQDN nor an IP literal.

  Args:
    cfg: Configuration whose `windows_hosts` are searched.
    target: Pre-validated alias, hostname, IP literal, or shortname.

  Returns:
    The matching alias, or `None` when no registered host matches.

  Raises:
    KeyError: If `target` is a shortname shared by several registered hosts.
  """
  if target in cfg.windows_hosts:
    return target
  low = target.lower().rstrip(".")
  target_ip = _parse_ip_literal(low)
  for alias, entry in cfg.windows_hosts.items():
    entry_host = _entry_host(alias, entry).lower().rstrip(".")
    if low in (alias.lower(), entry_host):
      return alias
    if target_ip and _parse_ip_literal(entry_host) == target_ip:
      return alias
  if "." not in low and not target_ip:
    short_hits = sorted(
        alias
        for alias, entry in cfg.windows_hosts.items()
        if _host_dedupe_key(_entry_host(alias, entry)) == low
    )
    if len(short_hits) > 1:
      raise KeyError(
          f"Windows host {target!r} matches several registered hosts"
          f" {short_hits}; use the alias or full host name."
      )
    if short_hits:
      return short_hits[0]
  return None


def _apply_active_host(
    cfg: GemCadConfig, alias: str, entry: Mapping[str, Any]
) -> None:
  """Makes the `windows_hosts[alias]` entry the active host on `cfg`."""
  host = _validate_host_selector(_entry_host(alias, entry))
  cfg.active_windows_host_alias = alias
  cfg.windows_host = host
  cfg.is_local_windows = is_same_windows_machine(host)
  cfg.ssh_control_socket = (
      "" if cfg.is_local_windows else default_ssh_socket_for_host(host)
  )
  cfg.configured = True


def _config_and_selector(
    cfg_or_host: GemCadConfig | str,
    selector: str,
    explicit_config_path: str | None,
) -> tuple[GemCadConfig, str, bool]:
  """Returns `(cfg, selector, should_save)` for host registry helpers."""
  if isinstance(cfg_or_host, GemCadConfig):
    return cfg_or_host, selector, False
  return load_gemcad_config(explicit_config_path), cfg_or_host, True


def switch_active_windows_host(
    cfg_or_host: GemCadConfig | str,
    selector: str = "",
    *,
    ldap: str = "",
    explicit_config_path: str | None = None,
) -> dict[str, Any]:
  """Switches the active Windows host by alias, hostname, or shortname.

  Unregistered hosts are registered under their own name first, so standard
  OpenSSH aliases from `~/.ssh/config` can be selected directly. A
  `GemCadConfig` argument is mutated in place for the caller to save; a host
  string loads, updates, and saves the config at `explicit_config_path`.

  Args:
    cfg_or_host: Existing `GemCadConfig` instance or target host name string.
    selector: Target alias or host name when `cfg_or_host` is a `GemCadConfig`.
    ldap: Unused; accepted for parity with the internal API.
    explicit_config_path: Optional override path for loading and saving
      `cad_config.json` when `cfg_or_host` is a host string.

  Returns:
    Dictionary with the new active `alias`, `host`, and `windows_host`, the
    `previous_alias` / `previous_host`, and whether the active host `changed`.

  Raises:
    ValueError: If the selector is empty or not a plausible host name.
    KeyError: If the selector is a shortname shared by several hosts.
  """
  del ldap
  cfg, raw_target, should_save = _config_and_selector(
      cfg_or_host, selector, explicit_config_path
  )
  target = _validate_host_selector(raw_target)
  _ensure_legacy_host_migrated(cfg)
  prev_host = cfg.windows_host
  prev_alias = cfg.active_windows_host_alias
  alias = _resolve_host_alias(cfg, target)
  if alias is None:
    alias = target
    entry = {"host": alias}
  else:
    entry = _normalize_host_entry(alias, cfg.windows_hosts[alias])
  cfg.windows_hosts[alias] = entry
  _apply_active_host(cfg, alias, entry)
  if should_save:
    save_gemcad_config(cfg, explicit_config_path)
  return {
      **dict(entry),
      "ok": True,
      "alias": alias,
      "active": True,
      "host": cfg.windows_host,
      "windows_host": cfg.windows_host,
      "previous_alias": prev_alias,
      "previous_host": prev_host,
      "changed": prev_host != cfg.windows_host or prev_alias != alias,
  }


def remove_windows_host(
    cfg_or_host: GemCadConfig | str,
    selector: str = "",
    *,
    ldap: str = "",
    explicit_config_path: str | None = None,
) -> dict[str, Any]:
  """Removes a registered Windows host, falling back to a remaining host.

  When the removed host was active, the most recently updated remaining entry
  (ties broken alphabetically by alias) becomes active; with no hosts left,
  the active host is cleared. Saving follows `switch_active_windows_host`.

  Args:
    cfg_or_host: Existing `GemCadConfig` instance or host name to remove.
    selector: Target alias or host name when `cfg_or_host` is a `GemCadConfig`.
    ldap: Unused; accepted for parity with the internal API.
    explicit_config_path: Optional override path for loading and saving
      `cad_config.json` when `cfg_or_host` is a host string.

  Returns:
    Dictionary with `removed_alias`, the `removed` entry, `was_active`, the
    resulting `active_alias` / `active_host`, and `remaining_count`.

  Raises:
    ValueError: If the selector is empty or not a plausible host name.
    KeyError: If no registered host matches the selector.
  """
  del ldap
  cfg, raw_target, should_save = _config_and_selector(
      cfg_or_host, selector, explicit_config_path
  )
  target = _validate_host_selector(raw_target)
  _ensure_legacy_host_migrated(cfg)
  alias = _resolve_host_alias(cfg, target)
  if alias is None:
    raise KeyError(
        f"Windows host or alias {target!r} is not registered. Configured"
        f" aliases: {sorted(cfg.windows_hosts)}"
    )
  removed_entry = cfg.windows_hosts.pop(alias)
  removed_host = _entry_host(alias, removed_entry)
  removed_ip = _parse_ip_literal(removed_host)
  active_ip = _parse_ip_literal(cfg.windows_host)
  was_active = (
      alias == cfg.active_windows_host_alias
      or removed_host.lower() == cfg.windows_host.lower()
      or (bool(removed_ip) and removed_ip == active_ip)
  )
  if was_active:
    valid_remaining: dict[str, dict[str, Any]] = {}
    for remaining_alias, remaining_entry in cfg.windows_hosts.items():
      try:
        valid_remaining[remaining_alias] = _normalize_host_entry(
            remaining_alias, remaining_entry
        )
      except ValueError:
        continue
    if valid_remaining:
      stamps = {
          remaining_alias: str(remaining_entry.get("updated_at_utc") or "")
          for remaining_alias, remaining_entry in valid_remaining.items()
      }
      latest = max(stamps.values())
      fallback_alias = min(
          remaining_alias
          for remaining_alias, timestamp in stamps.items()
          if timestamp == latest
      )
      cfg.windows_hosts[fallback_alias] = valid_remaining[fallback_alias]
      _apply_active_host(cfg, fallback_alias, valid_remaining[fallback_alias])
    else:
      cfg.windows_host = ""
      cfg.active_windows_host_alias = ""
      cfg.ssh_control_socket = ""
      cfg.is_local_windows = False
      cfg.configured = False
  if should_save:
    save_gemcad_config(cfg, explicit_config_path)
  return {
      "ok": True,
      "removed_alias": alias,
      "removed": {**dict(removed_entry), "alias": alias, "host": removed_host},
      "was_active": was_active,
      "active_alias": cfg.active_windows_host_alias,
      "active_host": cfg.windows_host,
      "remaining_count": len(cfg.windows_hosts),
  }


def select_active_uplink_host(*args: Any, **kwargs: Any) -> bool:
  del args, kwargs
  return False


def is_same_windows_machine(
    host: str = "", *, os_name: str | None = None
) -> bool:
  """Returns True when `host` identifies this local Windows machine."""
  eff_os = os.name if os_name is None else os_name
  if eff_os != "nt":
    return False
  norm_host = host.strip().lower()
  if not norm_host or norm_host.strip("[]") in (
      "localhost",
      "127.0.0.1",
      "::1",
  ):
    return True
  local_raw = _safe_gethostname() or os.environ.get("COMPUTERNAME", "").strip()
  local_name = local_raw.lower().split(".", 1)[0]
  return bool(local_name and norm_host.split(".", 1)[0] == local_name)


def is_inbound_ssh_capable_host(host: str = "") -> bool:
  return bool((host or "").strip())


def default_ssh_socket_for_host(host: str) -> str:
  safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", (host or "default").strip())
  return str(resolve_config_path().parent / f"ssh_{safe}.sock")


def clear_cached_host_connections(
    cfg: GemCadConfig | None = None,
    *,
    close_other_ssh_sockets: bool = False,
) -> dict[str, Any]:
  """Clears in-process host discovery caches after a host change.

  Args:
    cfg: Unused; accepted for parity with the internal API.
    close_other_ssh_sockets: Unused; external mode keeps no shared SSH control
      sockets to close.

  Returns:
    Dictionary describing the cleared caches and closed SSH sockets.
  """
  del cfg, close_other_ssh_sockets
  _USER_CLOUDTOPS_CACHE.clear()
  return {"discovery_caches_cleared": True, "closed_ssh_sockets": []}


def check_windows_transport_fast_reachable(
    cfg: GemCadConfig | str | None = None, *, timeout_s: float = 1.0
) -> dict[str, Any]:
  """Checks whether a local or configured Windows transport is reachable.

  Args:
    cfg: Optional `GemCadConfig`, config file path string, or None to load the
      default config.
    timeout_s: Timeout in seconds reported for SSH transport checks.

  Returns:
    Reachability status dictionary including `reachable` and `mode`.
  """
  eff_cfg = cfg if isinstance(cfg, GemCadConfig) else load_gemcad_config(cfg)
  if os.name == "nt" or eff_cfg.is_local_windows:
    return {"reachable": True, "mode": "local_windows_loopback"}
  if eff_cfg.windows_host:
    return {
        "reachable": False,
        "mode": "standard_ssh",
        "windows_host": eff_cfg.windows_host,
        "timeout_s": timeout_s,
    }
  return {"reachable": False, "mode": "unconfigured"}


def ensure_managed_ssh_config(*args: Any, **kwargs: Any) -> dict[str, Any]:
  del args, kwargs
  return {"ok": True, "mode": "standard_ssh"}


def ensure_ssh_helper_scripts(*args: Any, **kwargs: Any) -> dict[str, Any]:
  del args, kwargs
  return {"ok": True, "mode": "standard_ssh"}


def ensure_ssh_tunnel(*args: Any, **kwargs: Any) -> dict[str, Any]:
  del args, kwargs
  return {
      "ok": False,
      "mode": "standard_ssh",
      "errors": [
          "Configure an SSH host in ~/.ssh/config or run locally on Windows."
      ],
  }


def run_adapter_ensure_tunnel_action(
    adapter_name: str,
    status_fn: Callable[[], Mapping[str, Any]],
    *,
    config_loader: Callable[[], GemCadConfig] | None = None,
    clear_cache_fn: Callable[[], None] | None = None,
    include_all_suites: bool = False,
) -> dict[str, Any]:
  """Ensures the Windows SSH tunnel and merges fresh adapter status.

  Args:
    adapter_name: Normalized adapter name (or `"all"`).
    status_fn: Zero-arg callable returning fresh adapter or hub status fields.
    config_loader: Optional explicit `GemCadConfig` loader callable.
    clear_cache_fn: Optional callback to invalidate stale probe caches first.
    include_all_suites: Forwarded to `ensure_ssh_tunnel` when bringing up
      multi-suite tunnels.

  Returns:
    JSON-serializable `ensure_tunnel` response dict matching the internal API.
  """
  if callable(clear_cache_fn):
    clear_cache_fn()
  loader = config_loader or (
      lambda: load_gemcad_config(allow_benchmark_autodetect=False)
  )
  cfg = loader()
  tunnel = ensure_ssh_tunnel(
      cfg,
      include_all_suites=include_all_suites,
      adapter=adapter_name,
  )
  status_fields = dict(status_fn())
  return {
      "status": "ok",
      "action": "ensure_tunnel",
      "tunnel": tunnel,
      **status_fields,
  }


def expected_sw_daemon_version() -> str:
  return "external-1.0"


_SW_COM_HELPER_SECTIONS = (
    "COMMON_SW_PREAMBLE",
    "COSMOS_NATIVE_STATIC_HELPER",
    "COSMOS_3D_THERMAL_AND_CFD_SOLVER",
    "ASM_COMPONENT_AND_GEAR_HELPER",
    "DFM_AND_DIMXPERT_COM_HELPER",
)


def _assemble_sw_com_helpers(helpers_src_path: pathlib.Path) -> str:
  """Assembles executable `sw_com_helpers_runtime.py` text from `sw_com_helpers.py`."""
  ns: dict[str, Any] = {"__file__": str(helpers_src_path)}
  try:
    exec(  # pylint: disable=exec-used
        compile(
            helpers_src_path.read_text(encoding="utf-8"),
            str(helpers_src_path),
            "exec",
        ),
        ns,
    )
    parts = [str(ns.get(k) or "") for k in _SW_COM_HELPER_SECTIONS if ns.get(k)]
    if parts:
      return "\n\n".join(parts) + "\n"
  except Exception:  # pylint: disable=broad-exception-caught
    return ""
  return ""


def _read_first_runtime_file(candidates: Sequence[pathlib.Path]) -> str:
  for cand in candidates:
    try:
      if cand.is_file():
        return cand.read_text(encoding="utf-8")
    except OSError:
      continue
  return ""


def load_worker_daemon_and_helpers_sources(
    *args: Any, **kwargs: Any
) -> dict[str, str]:
  """Loads bundled SolidWorks COM helper sources in external mode.

  External mode runs SolidWorks in-process via `_LocalSwComBridge` and does not
  deploy templated remote daemon scripts, so only the hydrated helper/toolkit
  assets consumed by `_stage_local_runtime_files` are loaded here.
  """
  del args, kwargs
  out: dict[str, str] = {
      "toolkit_py": "",
      "capabilities_py": "",
      "sdk_py": "",
      "catalog_json": "",
      "helpers_py": "",
  }
  raw_here = pathlib.Path(__file__).parent
  res_here = pathlib.Path(__file__).resolve().parent
  base_dirs: list[pathlib.Path] = []
  source_tree_roots: list[pathlib.Path] = []
  for candidate_dir in (raw_here, res_here):
    if candidate_dir not in base_dirs:
      base_dirs.append(candidate_dir)
    if candidate_dir.name == "external_runtime":
      for parent_dir in (candidate_dir.parent, candidate_dir.parent.parent):
        if parent_dir not in source_tree_roots:
          source_tree_roots.append(parent_dir)

  def _find_in_subdirs(
      subdirs: Sequence[str], filename: str
  ) -> list[pathlib.Path]:
    cands: list[pathlib.Path] = []
    for base in base_dirs:
      for sub in subdirs:
        cands.append(base / sub / filename if sub else base / filename)
    for root in source_tree_roots:
      cands.append(root / "harness" / filename)
    return cands

  harness_files = (
      ("toolkit_py", "sw_full_toolkit.py"),
      ("capabilities_py", "sw_client_capabilities.py"),
      ("sdk_py", "solidworks_sdk.py"),
      ("catalog_json", "sw_tool_catalog.json"),
  )
  for key, fname in harness_files:
    out[key] = _read_first_runtime_file(
        _find_in_subdirs(("harness", ""), fname)
    )

  for hc in _find_in_subdirs(("harness", ""), "sw_com_helpers.py"):
    if hc.is_file():
      assembled = _assemble_sw_com_helpers(hc)
      if assembled:
        out["helpers_py"] = assembled
        break
  if not out["helpers_py"]:
    out["helpers_py"] = _read_first_runtime_file(
        _find_in_subdirs(("harness", ""), "sw_com_helpers_runtime.py")
    )
  return out


def _run_remote_powershell_python(*args: Any, **kwargs: Any) -> dict[str, Any]:
  del args, kwargs
  return {
      "ok": False,
      "error": (
          "Run directly on Windows or configure an SSH host in ~/.ssh/config."
      ),
  }


def run_remote_windows_python(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return _run_remote_powershell_python(*args, **kwargs)


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_STALE_SHUTDOWN_WAIT_S = 1.5
_POLL_INTERVAL_S = 0.05


def _probe_local_worker_health(
    port: int,
    timeout_s: float = 0.25,
    *,
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
  """Queries `GET http://127.0.0.1:<port>/health` without proxy interference.

  Args:
    port: Loopback TCP port of the local CAD worker.
    timeout_s: HTTP request timeout in seconds.
    headers: Optional HTTP headers to include on the probe request.

  Returns:
    Parsed JSON dictionary on a valid response, or `None` when unreachable or
    not returning a JSON object.
  """
  req = urllib.request.Request(
      f"http://127.0.0.1:{int(port)}/health",
      headers=dict(headers or {}),
      method="GET",
  )
  try:
    with _LOOPBACK_OPENER.open(
        req, timeout=max(0.05, float(timeout_s))
    ) as resp:
      raw = resp.read().decode("utf-8", errors="replace")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else None
  except (OSError, ValueError, urllib.error.URLError):
    return None


def _request_local_worker_shutdown(
    port: int,
    timeout_s: float = 1.0,
    *,
    headers: Mapping[str, str] | None = None,
) -> None:
  """Sends a best-effort `POST /shutdown` to a stale local loopback worker."""
  req_headers = {"Content-Type": "application/json", **dict(headers or {})}
  req = urllib.request.Request(
      f"http://127.0.0.1:{int(port)}/shutdown",
      data=b"{}",
      headers=req_headers,
      method="POST",
  )
  try:
    with _LOOPBACK_OPENER.open(req, timeout=max(0.1, float(timeout_s))):
      pass
  except (OSError, ValueError, urllib.error.URLError):
    # Stale worker may already have exited or closed the socket on shutdown.
    pass


_read_loopback_token_file = transport_backends.read_loopback_token_file


def _loopback_auth_headers(
    env_keys: Sequence[str] = ("GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN"),
) -> dict[str, str]:
  """Returns read-only `X-GemCAD-Token` headers from env or token file."""
  return transport_backends.loopback_auth_headers(env_keys=env_keys)


def _is_healthy_matching_worker(
    health: Mapping[str, Any] | None,
    expected_daemon_version: str,
    *,
    expected_python_exe: str = "",
) -> bool:
  """Returns True when `health` reports `ok` and matches version/interpreter."""
  if not isinstance(health, Mapping) or health.get("status") != "ok":
    return False
  if expected_daemon_version and (
      health.get("daemon_version") != expected_daemon_version
  ):
    return False
  reported_py = str(health.get("python_executable") or "").strip()
  if (
      expected_python_exe
      and reported_py
      and _norm_path_for_compare(reported_py)
      != _norm_path_for_compare(expected_python_exe)
  ):
    return False
  return True


def _stop_stale_local_worker(
    port: int,
    *,
    probe_fn: Callable[[int, float], Mapping[str, Any] | None],
    shutdown_fn: Callable[[int], None],
    wait_s: float = _STALE_SHUTDOWN_WAIT_S,
) -> None:
  """Requests shutdown of a stale worker and waits until its port clears."""
  shutdown_fn(port)
  deadline = time.monotonic() + max(0.0, float(wait_s))
  while time.monotonic() < deadline:
    if probe_fn(port, 0.2) is None:
      return
    remaining = deadline - time.monotonic()
    if remaining > 0:
      time.sleep(min(_POLL_INTERVAL_S, remaining))


def _find_companion_daemon_core_source() -> pathlib.Path | None:
  """Locates `daemon_http_core.py` across repo or packaged external layouts.

  Returns:
    Path to the first readable `daemon_http_core.py`, or `None` if not found.
  """
  here = pathlib.Path(__file__).resolve().parent
  for cand in (
      here / "daemon_http_core.py",
      here / "tool_harness" / "daemon_http_core.py",
      here.parent / "tool_harness" / "daemon_http_core.py",
      here.parent.parent / "tool_harness" / "daemon_http_core.py",
      here / "runtime" / "daemon_http_core.py",
      here.parent / "runtime" / "tool_harness" / "daemon_http_core.py",
  ):
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None


def _find_companion_license_preflight_source() -> pathlib.Path | None:
  """Locates `license_preflight.py` across repo or packaged external layouts."""
  here = pathlib.Path(__file__).resolve().parent
  for cand in (
      here / "license_preflight.py",
      here.parent / "license_preflight.py",
      here / "runtime" / "license_preflight.py",
      here.parent / "runtime" / "license_preflight.py",
  ):
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None


def _find_companion_corp_overlay_source() -> pathlib.Path | None:
  """Locates `corp_overlay.py` across repo or packaged external layouts."""
  here = pathlib.Path(__file__).resolve().parent
  for cand in (
      here / "corp_overlay.py",
      here.parent / "corp_overlay.py",
      here / "runtime" / "corp_overlay.py",
      here.parent / "runtime" / "corp_overlay.py",
  ):
    try:
      if cand.is_file():
        return cand
    except OSError:
      continue
  return None


def _stage_companion_daemon_core(pool_dir: pathlib.Path) -> None:
  """Copies co-located `daemon_http_core.py`, `license_preflight.py`, and `corp_overlay.py`."""
  for cand, dst_name in (
      (_find_companion_daemon_core_source(), "daemon_http_core.py"),
      (_find_companion_license_preflight_source(), "license_preflight.py"),
      (_find_companion_corp_overlay_source(), "corp_overlay.py"),
  ):
    if cand is None:
      continue
    try:
      pool_dir.mkdir(parents=True, exist_ok=True)
      dst = pool_dir / dst_name
      if cand.resolve() != dst.resolve():
        dst.write_text(cand.read_text(encoding="utf-8"), encoding="utf-8")
    except OSError:
      continue


def _resolve_or_stage_daemon_script(
    adapter_name: str,
    daemon_py: str | os.PathLike[str],
    pool_dir: pathlib.Path,
) -> tuple[pathlib.Path | None, str]:
  """Validates a daemon script path or stages inline daemon source on disk.

  Args:
    adapter_name: Sanitized CAD suite identifier.
    daemon_py: Existing `.py` path or inline Python source string.
    pool_dir: Directory under `${GEMCAD_DATA_DIR}` for staging inline source.

  Returns:
    Tuple `(script_path, error_message)` where `script_path` is `None` on error.
  """
  raw = os.fspath(daemon_py) if daemon_py else ""
  if not raw.strip():
    return (
        None,
        f"Missing daemon_py source or script path for '{adapter_name}'.",
    )

  if "\n" not in raw and "\r" not in raw:
    candidate = pathlib.Path(raw).expanduser()
    try:
      is_existing_file = candidate.is_file()
    except OSError:
      is_existing_file = False
    if is_existing_file:
      _stage_companion_daemon_core(pool_dir)
      return candidate.absolute(), ""
    stripped = raw.strip()
    looks_like_path = (
        stripped.lower().endswith(".py")
        or "/" in stripped
        or "\\" in stripped
        or stripped.startswith(".")
    )
    if looks_like_path:
      return None, f"CAD worker daemon script not found: {raw}"

  tmp: pathlib.Path | None = None
  try:
    pool_dir.mkdir(parents=True, exist_ok=True)
    _stage_companion_daemon_core(pool_dir)
    dst = (pool_dir / f"{adapter_name}_pool_daemon.py").absolute()
    tmp_name = (
        f".{adapter_name}_pool_daemon.{os.getpid()}.{threading.get_ident()}.tmp"
    )
    tmp = pool_dir / tmp_name
    tmp.write_text(raw, encoding="utf-8")
    tmp.replace(dst)
    if adapter_name == "creo":
      here_raw = pathlib.Path(__file__).parent
      here_res = here_raw.resolve()
      for cand in (
          here_raw
          / "tool_harness"
          / "runtime_scripts"
          / "creo_otk_bridge.java.tmpl",
          here_raw.parent
          / "tool_harness"
          / "runtime_scripts"
          / "creo_otk_bridge.java.tmpl",
          here_raw.parent.parent
          / "tool_harness"
          / "runtime_scripts"
          / "creo_otk_bridge.java.tmpl",
          here_res.parent
          / "tool_harness"
          / "runtime_scripts"
          / "creo_otk_bridge.java.tmpl",
          here_res.parent.parent
          / "tool_harness"
          / "runtime_scripts"
          / "creo_otk_bridge.java.tmpl",
          here_raw / "runtime_scripts" / "CreoOtkBridge.java",
          here_raw.parent / "runtime_scripts" / "CreoOtkBridge.java",
      ):
        if cand.is_file():
          rt_dst = pool_dir / "runtime_scripts" / "CreoOtkBridge.java"
          rt_dst.parent.mkdir(parents=True, exist_ok=True)
          rt_dst.write_bytes(cand.read_bytes())
          break
    return dst, ""
  except OSError as exc:
    if tmp is not None:
      try:
        tmp.unlink(missing_ok=True)
      except OSError:
        # Best-effort cleanup of temp staging file after failed write.
        pass
    return None, f"Failed to stage {adapter_name} worker daemon script: {exc}"


def _build_local_worker_env(
    *,
    client_user: str,
    data_dir: pathlib.Path,
    loopback_token: str,
    token_path: pathlib.Path,
    pool_dir: pathlib.Path | None = None,
) -> dict[str, str]:
  """Builds child environment variables for local Session-1 CAD workers."""
  child_env = dict(os.environ)
  eff_pool_dir = (
      pool_dir if pool_dir is not None else (data_dir / "cad_pool")
  ).absolute()
  pp_dirs: list[str] = [str(eff_pool_dir)]
  for companion_name, finder_fn in (
      ("daemon_http_core.py", _find_companion_daemon_core_source),
      ("license_preflight.py", _find_companion_license_preflight_source),
      ("corp_overlay.py", _find_companion_corp_overlay_source),
  ):
    if not (eff_pool_dir / companion_name).is_file():
      companion_src = finder_fn()
      if companion_src is not None:
        companion_parent = str(companion_src.resolve().parent)
        if companion_parent not in pp_dirs:
          pp_dirs.append(companion_parent)
  existing_pp = child_env.get("PYTHONPATH", "")
  if existing_pp:
    pp_dirs.append(existing_pp)
  child_env.update({
      "PYTHONDONTWRITEBYTECODE": "1",
      "PYTHONUNBUFFERED": "1",
      "PYTHONUTF8": "1",
      "PYTHONPATH": os.pathsep.join(pp_dirs),
      "GEMCAD_CLIENT_USER": client_user,
      "GEMCAD_DATA_DIR": str(data_dir),
      "GEMCAD_DAEMON_TOKEN": loopback_token,
      "GEMCAD_LOOPBACK_TOKEN": loopback_token,
      "GEMCAD_LOOPBACK_TOKEN_PATH": str(token_path),
      "GEMCAD_LOOPBACK_AUTH_HEADER": "X-GemCAD-Token",
  })
  return child_env


def _terminate_spawned_handles(spawned: Sequence[tuple[int, Any]]) -> None:
  """Best-effort termination for newly spawned worker handles that failed."""
  for _, proc in spawned:
    poll_fn = getattr(proc, "poll", None)
    if callable(poll_fn):
      try:
        if poll_fn() is not None:
          continue
      except OSError:
        continue
    term_fn = getattr(proc, "terminate", None) or getattr(proc, "kill", None)
    if callable(term_fn):
      try:
        term_fn()
      except OSError:
        # Process already exited or cannot be signaled during cleanup.
        pass


def _spawn_local_workers(
    *,
    worker_ports: Sequence[int],
    python_exe: str,
    daemon_script_path: pathlib.Path,
    pool_dir: pathlib.Path,
    client_user: str,
    child_env: Mapping[str, str],
    expected_daemon_version: str,
    probe_fn: Callable[[int, float], Mapping[str, Any] | None],
    shutdown_fn: Callable[[int], None],
    spawner: Callable[..., Any],
    force_restart: bool = False,
) -> tuple[list[tuple[int, Any]], list[int], list[str]]:
  """Spawns missing or stale local workers; returns handles, reused, errors."""
  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(
      subprocess, "CREATE_NEW_PROCESS_GROUP", 0
  )
  pool_dir.mkdir(parents=True, exist_ok=True)
  spawned: list[tuple[int, Any]] = []
  reused_ports: list[int] = []
  spawn_errors: list[str] = []

  try:
    for worker_id, port in enumerate(worker_ports):
      existing = probe_fn(port, 0.25)
      if not force_restart and _is_healthy_matching_worker(
          existing, expected_daemon_version, expected_python_exe=python_exe
      ):
        reused_ports.append(port)
        continue
      if isinstance(existing, Mapping) and existing.get("status") == "ok":
        _stop_stale_local_worker(
            port, probe_fn=probe_fn, shutdown_fn=shutdown_fn
        )

      cmd = [
          python_exe,
          "-B",
          "-u",
          str(daemon_script_path),
          str(worker_id),
          str(port),
          f"--client_user={client_user}",
      ]
      try:
        proc = spawner(
            cmd,
            cwd=str(pool_dir),
            env=dict(child_env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creationflags,
            close_fds=True,
        )
        spawned.append((port, proc))
      except OSError as exc:
        spawn_errors.append(f"port {port}: {exc}")
  except Exception:
    _terminate_spawned_handles(spawned)
    raise
  return spawned, reused_ports, spawn_errors


def _wait_for_local_workers(
    spawned: Sequence[tuple[int, Any]],
    *,
    probe_fn: Callable[[int, float], Mapping[str, Any] | None],
    expected_daemon_version: str,
    warmup_deadline_s: float,
) -> tuple[set[int], dict[int, int], list[tuple[int, Any]]]:
  """Polls newly spawned workers until ready, exited, or `warmup_deadline_s`."""
  healthy_ports: set[int] = set()
  exited_ports: dict[int, int] = {}
  deadline = time.monotonic() + float(warmup_deadline_s)

  while True:
    pending = [
        (port, proc)
        for port, proc in spawned
        if port not in healthy_ports and port not in exited_ports
    ]
    if not pending:
      break
    for port, proc in pending:
      if _is_healthy_matching_worker(
          probe_fn(port, 0.25), expected_daemon_version
      ):
        healthy_ports.add(port)
        continue
      poll_fn = getattr(proc, "poll", None)
      if callable(poll_fn):
        exit_code = poll_fn()
        if exit_code is not None:
          exited_ports[port] = int(exit_code)
    if len(healthy_ports) + len(exited_ports) >= len(spawned):
      break
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      break
    time.sleep(min(_POLL_INTERVAL_S, remaining))

  timed_out = [
      (port, proc)
      for port, proc in spawned
      if port not in healthy_ports and port not in exited_ports
  ]
  return healthy_ports, exited_ports, timed_out


def deploy_cad_pool_daemon(
    cfg: GemCadConfig | None = None,
    *,
    adapter_name: str = "cad",
    daemon_py: str | os.PathLike[str] = "",
    local_ports: Sequence[int] = (),
    remote_base_port: int = 0,
    expected_daemon_version: str = "",
    warmup_deadline_s: float = 10.0,
    popen_fn: Callable[..., Any] | None = None,
    health_probe_fn: (
        Callable[[int, float], Mapping[str, Any] | None] | None
    ) = None,
    shutdown_fn: Callable[[int], None] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
    os_name: str | None = None,
    force_restart: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
  """Launches local Windows CAD worker daemons directly in Session 1.

  Uses `subprocess.Popen` with `CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP`
  without scheduled tasks, hosts-file edits, or elevation. Provisions the
  owner-only loopback bearer token via
  `transport_backends.LocalWindowsTransport` and plumbs `GEMCAD_DAEMON_TOKEN`,
  `GEMCAD_LOOPBACK_TOKEN`, and `GEMCAD_LOOPBACK_TOKEN_PATH` in the child
  environment so all CAD daemons enforce loopback authentication end-to-end.

  Args:
    cfg: Optional `GemCadConfig` for the target CAD host.
    adapter_name: Logical CAD suite identifier (e.g., `nx`, `creo`, `allegro`).
    daemon_py: Path to a worker daemon `.py` file or inline Python source text.
    local_ports: Requested worker ports (determines worker pool cardinality).
    remote_base_port: Base loopback port for local Windows workers.
    expected_daemon_version: Optional daemon version required to reuse an
      already-running worker on a target port.
    warmup_deadline_s: Seconds to poll newly spawned workers until healthy; pass
      `0.0` to skip warmup polling after spawn.
    popen_fn: Optional `subprocess.Popen`-compatible factory for testing.
    health_probe_fn: Optional health probe override `(port, timeout_s) -> dict`.
    shutdown_fn: Optional stale-worker shutdown hook `(port) -> None`.
    data_dir: Optional data directory override for staging and token storage.
    os_name: Optional `os.name` override for testing.
    force_restart: When True, stops and respawns even matching healthy workers.
    **kwargs: Ignored compatibility keyword arguments.

  Returns:
    Structured deployment dictionary containing `ok`, `launch_method`, `ports`,
    `pids`, and `workers_online` on success, or `ok: False` and a descriptive
    `error` on failure.
  """
  del kwargs
  eff_os = os.name if os_name is None else os_name
  clean_name = (
      re.sub(r"[^a-z0-9_]", "", (adapter_name or "cad").strip().lower())
      or "cad"
  )
  windows_host = (
      str(getattr(cfg, "windows_host", "") or "").strip()
      if cfg is not None
      else ""
  )
  is_local_cfg = (
      bool(getattr(cfg, "is_local_windows", True)) if cfg is not None else True
  )

  if eff_os != "nt":
    return {
        "ok": False,
        "deployed": False,
        "adapter": clean_name,
        "error": (
            "Local Windows CAD daemon launch requires running on Windows; start"
            " the daemon on your Windows workstation or connect via OpenSSH."
        ),
    }

  if not is_local_cfg or (
      windows_host and not is_same_windows_machine(windows_host, os_name=eff_os)
  ):
    return {
        "ok": False,
        "deployed": False,
        "adapter": clean_name,
        "windows_host": windows_host,
        "error": (
            f"Target host '{windows_host or 'remote'}' is not the local Windows"
            " machine; start the CAD worker daemon on that workstation or"
            " connect via standard OpenSSH."
        ),
    }

  if data_dir is not None:
    eff_data_dir = pathlib.Path(data_dir).expanduser().absolute()
  elif cfg is not None and getattr(cfg, "config_path", ""):
    eff_data_dir = pathlib.Path(cfg.config_path).expanduser().absolute().parent
  else:
    eff_data_dir = resolve_config_path().absolute().parent

  transport = transport_backends.LocalWindowsTransport(data_dir=eff_data_dir)
  worker_ports: list[int] = []
  if remote_base_port > 0:
    worker_ports = list(
        transport.resolve_worker_ports(
            clean_name, local_ports, int(remote_base_port)
        )
    )
  elif local_ports:
    worker_ports = [int(p) for p in local_ports]
  if not worker_ports:
    return {
        "ok": False,
        "deployed": False,
        "adapter": clean_name,
        "error": f"No loopback worker ports specified for '{clean_name}'.",
    }

  python_exe = resolve_local_windows_python_exe(os_name=eff_os)
  if not python_exe or gemcad_uplink.is_windows_store_python_stub(python_exe):
    return {
        "ok": False,
        "deployed": False,
        "adapter": clean_name,
        "error": (
            "No valid 64-bit Windows Python interpreter found (Microsoft Store"
            " WindowsApps stubs are excluded). Install 64-bit Python 3.10+."
        ),
    }

  pool_dir = eff_data_dir / "cad_pool"
  daemon_script_path, stage_err = _resolve_or_stage_daemon_script(
      clean_name, daemon_py, pool_dir
  )
  if daemon_script_path is None:
    return {
        "ok": False,
        "deployed": False,
        "adapter": clean_name,
        "error": stage_err,
    }

  loopback_token = transport.load_or_create_loopback_token()
  auth_headers = transport.build_auth_headers()
  if health_probe_fn is None:
    probe_fn = lambda port, timeout_s: _probe_local_worker_health(
        port, timeout_s=timeout_s, headers=auth_headers
    )
  else:
    probe_fn = health_probe_fn
  if shutdown_fn is None:
    eff_shutdown_fn = lambda port: _request_local_worker_shutdown(
        port, headers=auth_headers
    )
  else:
    eff_shutdown_fn = shutdown_fn

  client_user = _extract_human_ldap() or "user"
  child_env = _build_local_worker_env(
      client_user=client_user,
      data_dir=eff_data_dir,
      loopback_token=loopback_token,
      token_path=transport.token_path,
      pool_dir=pool_dir,
  )
  spawned, reused_ports, spawn_errors = _spawn_local_workers(
      worker_ports=worker_ports,
      python_exe=python_exe,
      daemon_script_path=daemon_script_path,
      pool_dir=pool_dir,
      client_user=client_user,
      child_env=child_env,
      expected_daemon_version=expected_daemon_version,
      probe_fn=probe_fn,
      shutdown_fn=eff_shutdown_fn,
      spawner=subprocess.Popen if popen_fn is None else popen_fn,
      force_restart=force_restart,
  )

  warmup_errors: list[str] = list(spawn_errors)
  if spawned and float(warmup_deadline_s) > 0.0:
    healthy_spawned, exited_ports, timed_out = _wait_for_local_workers(
        spawned,
        probe_fn=probe_fn,
        expected_daemon_version=expected_daemon_version,
        warmup_deadline_s=float(warmup_deadline_s),
    )
    for port, rc in sorted(exited_ports.items()):
      warmup_errors.append(f"port {port}: worker exited early (rc={rc})")
    if timed_out:
      _terminate_spawned_handles(timed_out)
      for port, _ in timed_out:
        warmup_errors.append(
            f"port {port}: worker did not report healthy within"
            f" {float(warmup_deadline_s):.1f}s"
        )
    online_spawned = healthy_spawned
  else:
    online_spawned = {port for port, _ in spawned}

  online_set = online_spawned | set(reused_ports)
  if not online_set:
    _terminate_spawned_handles(spawned)
    return {
        "ok": False,
        "deployed": False,
        "launch_method": "local_popen",
        "adapter": clean_name,
        "ports": [],
        "pids": [],
        "workers_online": 0,
        "error": (
            f"Failed to start local {clean_name} worker daemon: "
            + "; ".join(warmup_errors)
        ),
    }

  active_ports = [p for p in worker_ports if p in online_set]
  online_pids = [int(proc.pid) for p, proc in spawned if p in online_spawned]
  result: dict[str, Any] = {
      "ok": True,
      "deployed": bool(online_pids),
      "reused_existing_pool": bool(reused_ports and not online_pids),
      "launch_method": "local_popen",
      "adapter": clean_name,
      "python_executable": python_exe,
      "daemon_script": str(daemon_script_path),
      "token_path": str(transport.token_path),
      "ports": active_ports,
      "pids": online_pids,
      "reused_ports": reused_ports,
      "workers_online": len(active_ports),
  }
  if warmup_errors:
    result["errors"] = warmup_errors
  return result


def deploy_remote_workers(*args: Any, **kwargs: Any) -> dict[str, Any]:
  return deploy_cad_pool_daemon(*args, **kwargs)


def rehome_bridge_worker_to_active_session(
    *args: Any, **kwargs: Any
) -> dict[str, Any]:
  del args, kwargs
  return {"ok": False, "status": "local_windows_only"}


def handle_uplink_handshake(*args: Any, **kwargs: Any) -> dict[str, Any]:
  del args, kwargs
  return {"ok": False, "status": "not_applicable_external"}


def detect_glinux_host_for_windows_setup(
    raw_host: str,
    *,
    normalized_host: str = "",
    ws_info: Mapping[str, Any] | None = None,
    cloudtop_instances: Sequence[Mapping[str, Any]] | None = None,
    probe_cloudtop: bool = False,
    ldap: str = "",
) -> tuple[bool, str, str, list[str]]:
  """Reports that external mode never rejects a host as a Linux workstation.

  Args:
    raw_host: User-supplied `workstation` or `windows_host` string.
    normalized_host: Pre-normalized hostname if already computed.
    ws_info: Unused; accepted for parity with the internal API.
    cloudtop_instances: Unused; accepted for parity with the internal API.
    probe_cloudtop: Unused; accepted for parity with the internal API.
    ldap: Unused; accepted for parity with the internal API.

  Returns:
    Tuple `(is_linux_host, norm_host, detection_source, detected_hosts)` that
    is always `(False, <normalized host>, "", [])`.
  """
  del ws_info, cloudtop_instances, probe_cloudtop, ldap
  resolved = normalize_windows_host(normalized_host) or normalize_windows_host(
      raw_host
  )
  return False, resolved, "", []


def _decode_subprocess_output(raw: str | bytes | None) -> str:
  """Decodes optional subprocess output and strips outer whitespace."""
  if isinstance(raw, bytes):
    return raw.decode("utf-8", "replace").strip()
  return str(raw or "").strip()


def format_subprocess_timeout_error(
    err: subprocess.TimeoutExpired,
    label: str = "Remote command",
    host: str = "",
) -> tuple[str, str]:
  """Formats `TimeoutExpired` without echoing the (possibly huge) argv.

  Args:
    err: Timeout raised by `subprocess.run`.
    label: Human-readable name of the timed-out command.
    host: Optional host the command targeted.

  Returns:
    Tuple `(message, partial_stdout)`; `message` includes up to 300 characters
    of partial stderr.
  """
  host_suffix = f" ({host})" if host else ""
  msg = f"{label} timed out after {err.timeout}s{host_suffix}."
  partial_stderr = _decode_subprocess_output(err.stderr)
  if partial_stderr:
    msg = f"{msg} stderr: {partial_stderr[:300]}"
  return msg, _decode_subprocess_output(err.stdout)


def resolve_linux_host_fqdn(*args: Any, **kwargs: Any) -> str:
  del args, kwargs
  return ""


def resolve_local_windows_python_exe(*, os_name: str | None = None) -> str:
  """Resolves a valid 64-bit Windows Python executable without Store stubs."""
  eff_os = os.name if os_name is None else os_name
  if eff_os == "nt":
    if not os.environ.get("GEMCAD_PYTHON", "").strip():
      venv_dir, venv_py = _resolve_plugin_data_venv_paths(eff_os=eff_os)
      if (
          venv_dir is not None
          and venv_py is not None
          and not gemcad_uplink.is_windows_store_python_stub(str(venv_py))
          and venv_py.is_file()
          and gemcad_uplink.is_64bit_windows_executable(str(venv_py))
          and _venv_has_pywin32_files(venv_dir)
      ):
        return str(venv_py)
    discovered = gemcad_uplink.discover_windows_python(os_name=eff_os)
    if (
        discovered
        and not gemcad_uplink.is_windows_store_python_stub(discovered)
        and os.path.isfile(discovered)
        and gemcad_uplink.is_64bit_windows_executable(discovered)
    ):
      return discovered
    exe = sys.executable or ""
    if (
        exe
        and struct.calcsize("P") == 8
        and not gemcad_uplink.is_windows_store_python_stub(exe)
        and os.path.isfile(exe)
        and gemcad_uplink.is_64bit_windows_executable(exe)
    ):
      return exe
    return ""
  return (
      sys.executable or shutil.which("python3") or shutil.which("python") or ""
  )


def build_bridge_unreachable_remediation(
    adapter_or_host: str = "", *args: Any, windows_host: str = "", **kwargs: Any
) -> str:
  del args, kwargs
  target = windows_host or adapter_or_host or "your Windows CAD workstation"
  return (
      f"Could not reach {target}. Run Antigravity directly on the Windows"
      " workstation (using Antigravity Remote Control for browser access), or"
      " verify standard SSH connectivity via `ssh <host>`."
  )


def build_glinux_host_rejection_report(
    *args: Any, **kwargs: Any
) -> dict[str, Any]:
  del args, kwargs
  return {"ok": False, "error": "Target host must be a Windows workstation."}


def build_gwindows_powershell_one_liner(*args: Any, **kwargs: Any) -> str:
  del args, kwargs
  return "python -m cad_worker --localhost"


def build_laptop_ssh_one_liner(
    host: str = "<windows-host>", *args: Any, **kwargs: Any
) -> str:
  del args, kwargs
  return f"ssh -N -L 18766:127.0.0.1:8766 {host}"


def build_ssh_tunnel_one_liner(
    host: str = "<windows-host>", *args: Any, **kwargs: Any
) -> str:
  del args, kwargs
  return f"ssh -N -L 18766:127.0.0.1:8766 {host}"


def build_windows_sync_bootstrap_cmd(*args: Any, **kwargs: Any) -> str:
  del args, kwargs
  return ""


_PYWIN32_INSTALL_LOCK = threading.Lock()


def _refresh_site_packages_for_pth() -> None:
  """Re-runs `site.addsitedir` on active site-packages dirs so `.pth` files load."""
  importlib.invalidate_caches()
  try:
    get_site_pkgs = getattr(site, "getsitepackages", None)
    if callable(get_site_pkgs):
      for sp_dir in get_site_pkgs():
        if sp_dir and os.path.isdir(sp_dir):
          site.addsitedir(sp_dir)
  except Exception:  # pylint: disable=broad-exception-caught
    pass
  if not getattr(site, "ENABLE_USER_SITE", False):
    return
  try:
    user_site = site.getusersitepackages()
    if user_site and os.path.isdir(user_site):
      site.addsitedir(user_site)
  except Exception:  # pylint: disable=broad-exception-caught
    return


def _is_abs_interpreter_path(python_exe: str, eff_os: str) -> bool:
  """Returns True for a local absolute interpreter path (no UNC/drive-relative)."""
  if not python_exe:
    return False
  if eff_os == "nt":
    if (
        len(python_exe) >= 3
        and python_exe[0].isalpha()
        and python_exe[1] == ":"
        and python_exe[2] in ("\\", "/")
    ):
      return True
    if python_exe.startswith(("\\\\", "//", "\\")):
      return False
    # Allow POSIX absolute paths only on POSIX hosts (cross-OS unit tests).
    return os.name != "nt" and python_exe.startswith("/")
  return os.path.isabs(python_exe)


def _norm_path_for_compare(path_str: str) -> str:
  """Normalizes POSIX or Windows drive paths for cross-OS equality checks."""
  cleaned = (path_str or "").strip()
  if not cleaned:
    return ""
  if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":":
    collapsed = ntpath.normpath(cleaned)
    return re.sub(r"/+", "/", collapsed.replace("\\", "/")).rstrip("/").lower()
  try:
    return os.path.normcase(os.path.abspath(cleaned))
  except OSError:
    return cleaned.replace("\\", "/").lower()


def _is_same_interpreter(eff_py: str) -> bool:
  """Returns True when `eff_py` refers to the running `sys.executable`."""
  if not eff_py or not sys.executable:
    return False
  return _norm_path_for_compare(eff_py) == _norm_path_for_compare(
      sys.executable
  )


def _is_inside_plugin_root(candidate: pathlib.Path) -> bool:
  """Returns True when `candidate` is inside `${PLUGIN_ROOT}`."""
  for root_key in (
      "ANTIGRAVITY_PLUGIN_ROOT",
      "PLUGIN_ROOT",
      "GEMCAD_PLUGIN_ROOT",
  ):
    raw_root = os.environ.get(root_key, "").strip()
    if not raw_root:
      continue
    try:
      cand_norm = _norm_path_for_compare(str(candidate.expanduser()))
      root_norm = _norm_path_for_compare(
          str(pathlib.Path(raw_root).expanduser())
      )
      if cand_norm == root_norm or cand_norm.startswith(root_norm + "/"):
        return True
    except OSError:
      continue
  return False


def _resolve_plugin_data_venv_paths(
    *, eff_os: str
) -> tuple[pathlib.Path | None, pathlib.Path | None]:
  """Resolves `${PLUGIN_DATA}/venv` and its interpreter outside `${PLUGIN_ROOT}`."""
  data_dir: pathlib.Path | None = None
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw = os.environ.get(env_key, "").strip()
    if not raw:
      continue
    cand = pathlib.Path(raw).expanduser()
    if not _is_abs_interpreter_path(str(cand), eff_os):
      continue
    if _is_inside_plugin_root(cand):
      continue
    data_dir = cand
    break
  if data_dir is None:
    if eff_os == "nt":
      local_app = os.environ.get("LOCALAPPDATA", "").strip()
      if local_app and _is_abs_interpreter_path(local_app, eff_os):
        data_dir = pathlib.Path(local_app) / "GemCAD"
    if data_dir is None:
      try:
        data_dir = pathlib.Path.home() / ".config" / "antigravity_cad"
      except (OSError, RuntimeError):
        return None, None
  venv_dir = data_dir / "venv"
  if eff_os == "nt":
    venv_py = venv_dir / "Scripts" / "python.exe"
  else:
    venv_py = venv_dir / "bin" / "python"
  return venv_dir, venv_py


def _venv_has_pywin32_files(venv_dir: pathlib.Path) -> bool:
  """Fast filesystem check for installed `pywin32` files inside a Windows venv."""
  sp_dir = venv_dir / "Lib" / "site-packages"
  try:
    return (
        (sp_dir / "pywin32.pth").is_file()
        or (sp_dir / "win32com").is_dir()
        or (sp_dir / "win32" / "lib" / "pywintypes.py").is_file()
    )
  except OSError:
    return False


def _is_bundled_shared_python(python_exe: str) -> bool:
  """Returns True when `python_exe` is Antigravity/Antigravity's shared bundled Python."""
  cleaned = (python_exe or "").strip()
  if not cleaned or _is_virtualenv_python(cleaned):
    return False
  norm_cand = _norm_path_for_compare(cleaned)
  for env_key in ("ANTIGRAVITY_BUNDLED_PYTHON", "ANTIGRAVITY_PYTHON"):
    raw_val = os.environ.get(env_key, "").strip()
    if raw_val and raw_val.lower() != "auto":
      if _norm_path_for_compare(raw_val) == norm_cand:
        return True
  norm_slash = cleaned.replace("\\", "/").lower()
  return any(
      marker in norm_slash
      for marker in (
          "/antigravity/python/",
          "/antigravity/python/",
          "/embeddedpython/",
      )
  )


def _sanitized_pip_subprocess_env() -> dict[str, str]:
  """Returns a copy of `os.environ` with all `GEMCAD_*` env vars stripped."""
  return {
      k: v
      for k, v in os.environ.items()
      if not str(k or "").strip().upper().startswith("GEMCAD_")
  }


def _pip_subprocess_cwd(eff_py: str) -> str:
  """Returns a safe existing working directory outside `${PLUGIN_ROOT}`."""
  try:
    parent = pathlib.Path(eff_py).parent
    if parent.is_dir():
      return str(parent)
  except OSError:
    pass
  return tempfile.gettempdir()


def _probe_pythoncom_for_interpreter(
    eff_py: str,
    *,
    eff_os: str,
    runner: Callable[..., Any],
    env: Mapping[str, str],
) -> bool:
  """Checks whether `pythoncom` is importable in `eff_py` (or current process)."""
  if not eff_py:
    return False
  if _is_same_interpreter(eff_py):
    _refresh_site_packages_for_pth()
    return (
        "pythoncom" in sys.modules
        or importlib.util.find_spec("pythoncom") is not None
    )
  if not _is_abs_interpreter_path(
      eff_py, eff_os
  ) or gemcad_uplink.is_windows_store_python_stub(eff_py):
    return False
  probe_kwargs: dict[str, Any] = {
      "check": False,
      "stdin": subprocess.DEVNULL,
      "capture_output": True,
      "text": True,
      "encoding": "utf-8",
      "errors": "replace",
      "cwd": _pip_subprocess_cwd(eff_py),
      "env": dict(env),
      "timeout": 15.0,
  }
  if eff_os == "nt":
    probe_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  try:
    proc = runner(
        [
            eff_py,
            "-c",
            (
                "import importlib.util, sys;"
                " sys.exit(0 if importlib.util.find_spec('pythoncom') else 1)"
            ),
        ],
        **probe_kwargs,
    )
    return int(getattr(proc, "returncode", 1) or 0) == 0
  except (OSError, subprocess.TimeoutExpired):
    return False


def _is_virtualenv_python(python_exe: str) -> bool:
  """Returns True when `python_exe` (or the current interpreter) is a venv."""
  cleaned = (python_exe or "").strip()
  if cleaned:
    try:
      py_path = pathlib.Path(cleaned)
      if (py_path.parent / "pyvenv.cfg").is_file() or (
          py_path.parent.parent / "pyvenv.cfg"
      ).is_file():
        return True
      if _is_same_interpreter(cleaned):
        return sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    except OSError:
      pass
    return False
  return sys.prefix != getattr(sys, "base_prefix", sys.prefix)


def _is_externally_managed_python(python_exe: str) -> bool:
  """Returns True when `python_exe` is PEP 668 / uv-managed."""
  cleaned = (python_exe or "").strip()
  if not cleaned:
    return False
  norm_low = cleaned.replace("\\", "/").lower()
  if "/uv/python/" in norm_low:
    return True
  try:
    py_path = pathlib.Path(cleaned)
    for marker in (
        py_path.parent / "EXTERNALLY-MANAGED",
        py_path.parent / "Lib" / "EXTERNALLY-MANAGED",
        py_path.parent.parent / "EXTERNALLY-MANAGED",
        py_path.parent.parent / "Lib" / "EXTERNALLY-MANAGED",
    ):
      if marker.is_file():
        return True
  except OSError:
    pass
  return False


def _find_local_uv_binary(*, os_name: str | None = None) -> str:
  """Locates a local `uv` executable without picking up untrusted CWD shims."""
  eff_os = os.name if os_name is None else os_name
  if solidcraft_bridge is not None and eff_os == os.name:
    found = solidcraft_bridge.safe_which("uv", which_fn=shutil.which) or ""
    if found:
      return found
  else:
    try:
      cwd_abs = os.path.normcase(os.path.abspath(os.getcwd()))
      cwd_real = os.path.normcase(os.path.realpath(cwd_abs))
    except OSError:
      cwd_abs = ""
      cwd_real = ""
    if cwd_abs:
      safe_dirs: list[str] = []
      for raw_dir in os.environ.get("PATH", "").split(os.pathsep):
        cleaned = raw_dir.strip().strip('"')
        if not cleaned or not _is_abs_interpreter_path(cleaned, eff_os):
          continue
        try:
          d_abs = os.path.normcase(os.path.abspath(cleaned))
          d_real = os.path.normcase(os.path.realpath(cleaned))
        except OSError:
          continue
        if d_abs in (cwd_abs, cwd_real) or d_real in (cwd_abs, cwd_real):
          continue
        safe_dirs.append(cleaned)
      if safe_dirs:
        on_path = shutil.which("uv", path=os.pathsep.join(safe_dirs)) or ""
        if on_path:
          try:
            cand_dir_abs = os.path.normcase(
                os.path.dirname(os.path.abspath(on_path))
            )
            cand_dir_real = os.path.normcase(
                os.path.dirname(os.path.realpath(on_path))
            )
            if cand_dir_abs not in (
                cwd_abs,
                cwd_real,
            ) and cand_dir_real not in (
                cwd_abs,
                cwd_real,
            ):
              return on_path
          except OSError:
            pass
  candidates: list[pathlib.Path] = []
  try:
    home: pathlib.Path | None = pathlib.Path.home()
  except (OSError, RuntimeError):
    home = None
  if eff_os == "nt":
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    cargo_home = os.environ.get("CARGO_HOME", "").strip()
    if home is not None:
      candidates.append(home / ".local" / "bin" / "uv.exe")
    if local_app and _is_abs_interpreter_path(local_app, eff_os):
      candidates.append(pathlib.Path(local_app) / "uv" / "uv.exe")
    if cargo_home and _is_abs_interpreter_path(cargo_home, eff_os):
      candidates.append(pathlib.Path(cargo_home) / "bin" / "uv.exe")
  elif home is not None:
    candidates.extend((
        home / ".local" / "bin" / "uv",
        home / ".cargo" / "bin" / "uv",
    ))
  for cand in candidates:
    try:
      if cand.is_file():
        return str(cand)
    except OSError:
      continue
  return ""


def build_pywin32_install_command_hint(
    python_exe: str = "",
    *,
    os_name: str | None = None,
) -> str:
  """Formats a safe manual install command for `pywin32` and `Pillow`."""
  eff_py = (python_exe or "").strip()
  in_venv = _is_virtualenv_python(eff_py) if eff_py else False
  if eff_py and not in_venv and _is_bundled_shared_python(eff_py):
    eff_os = os.name if os_name is None else os_name
    venv_dir, venv_py = _resolve_plugin_data_venv_paths(eff_os=eff_os)
    if venv_dir is not None and venv_py is not None:
      if _find_local_uv_binary(os_name=os_name):
        return (
            f'uv venv --no-config --python "{eff_py}" "{venv_dir}" && '
            f'uv pip install --no-config --python "{venv_py}"'
            " --only-binary=:all: pywin32 Pillow"
        )
      return (
          f'"{eff_py}" -m venv "{venv_dir}" && '
          f'"{venv_py}" -m pip install --only-binary=:all: pywin32 Pillow'
      )
  ext_managed = (
      _is_externally_managed_python(eff_py)
      if (eff_py and not in_venv)
      else False
  )
  if ext_managed:
    if _find_local_uv_binary(os_name=os_name):
      return (
          f'uv pip install --no-config --python "{eff_py}" --system'
          " --break-system-packages --only-binary=:all: pywin32 Pillow"
      )
    return (
        f'"{eff_py}" -m pip install --user --break-system-packages'
        " --only-binary=:all: pywin32 Pillow"
    )
  user_flag = "" if in_venv else "--user "
  if eff_py:
    return (
        f'"{eff_py}" -m pip install {user_flag}--only-binary=:all: pywin32'
        " Pillow"
    )
  return f"pip install {user_flag}--only-binary=:all: pywin32 Pillow"


def _is_usable_64bit_windows_python(eff_py: str, eff_os: str) -> bool:
  """Returns True when `eff_py` is a valid absolute 64-bit Windows Python."""
  if (
      not eff_py
      or not _is_abs_interpreter_path(eff_py, eff_os)
      or gemcad_uplink.is_windows_store_python_stub(eff_py)
  ):
    return False
  if _is_same_interpreter(eff_py):
    return struct.calcsize("P") == 8
  if eff_os == "nt" and os.path.isfile(eff_py):
    return bool(gemcad_uplink.is_64bit_windows_executable(eff_py))
  return True


def _install_com_packages_into_managed_venv(
    *,
    base_py: str,
    eff_os: str,
    uv_bin: str,
    runner: Callable[..., Any],
    sanitized_env: dict[str, str],
    deadline: float,
    prior_attempted: bool = False,
) -> dict[str, Any]:
  """Creates or reuses `${PLUGIN_DATA}/venv` and installs `pywin32` + `Pillow`."""
  venv_dir, venv_py = _resolve_plugin_data_venv_paths(eff_os=eff_os)
  if venv_dir is None or venv_py is None:
    return {
        "applicable": True,
        "has_pywin32": False,
        "attempted": prior_attempted,
        "installed": False,
        "python_executable": base_py,
        "needs_restart": False,
        "error": (
            "Cannot resolve writable `${PLUGIN_DATA}/venv` path to install"
            " pywin32 without mutating the bundled or pip-less Python runtime."
        ),
    }
  venv_py_str = str(venv_py)
  venv_dir_str = str(venv_dir)
  if venv_py.is_file() and _is_usable_64bit_windows_python(venv_py_str, eff_os):
    if _probe_pythoncom_for_interpreter(
        venv_py_str, eff_os=eff_os, runner=runner, env=sanitized_env
    ):
      return {
          "applicable": True,
          "has_pywin32": True,
          "attempted": prior_attempted,
          "installed": False,
          "python_executable": venv_py_str,
          "managed_venv": venv_dir_str,
          "needs_restart": not _is_same_interpreter(venv_py_str),
      }

  base_run_kwargs: dict[str, Any] = {
      "stdin": subprocess.DEVNULL,
      "capture_output": True,
      "text": True,
      "encoding": "utf-8",
      "errors": "replace",
      "cwd": _pip_subprocess_cwd(base_py),
      "env": sanitized_env,
  }
  if eff_os == "nt":
    base_run_kwargs["creationflags"] = getattr(
        subprocess, "CREATE_NO_WINDOW", 0
    )

  def _run_step(
      cmd: list[str], label: str, *, cwd_override: str = ""
  ) -> tuple[Any | None, dict[str, Any] | None]:
    remaining = max(1.0, deadline - time.monotonic())
    step_kwargs: dict[str, Any] = {**base_run_kwargs, "timeout": remaining}
    if cwd_override:
      step_kwargs["cwd"] = cwd_override
    try:
      return runner(cmd, check=False, **step_kwargs), None
    except subprocess.TimeoutExpired as exc:
      msg, _ = format_subprocess_timeout_error(exc, label=label)
      return None, {
          "applicable": True,
          "has_pywin32": False,
          "attempted": True,
          "installed": False,
          "python_executable": venv_py_str,
          "managed_venv": venv_dir_str,
          "needs_restart": False,
          "error": sanitize_ssh_error_detail(msg)[-400:],
      }
    except OSError as exc:
      return None, {
          "applicable": True,
          "has_pywin32": False,
          "attempted": True,
          "installed": False,
          "python_executable": venv_py_str,
          "managed_venv": venv_dir_str,
          "needs_restart": False,
          "error": sanitize_ssh_error_detail(
              f"Failed installing pywin32/Pillow ({label}): {exc}"
          )[-400:],
      }

  existed_before = venv_dir.exists()

  def _cleanup_new_venv() -> None:
    if not existed_before and venv_dir.exists():
      shutil.rmtree(venv_dir, ignore_errors=True)

  def _err_python_exe() -> str:
    return venv_py_str if venv_py.is_file() else base_py

  def _finalize_err(err_payload: dict[str, Any]) -> dict[str, Any]:
    _cleanup_new_venv()
    err_payload["python_executable"] = _err_python_exe()
    return err_payload

  if not venv_py.is_file() or not _is_usable_64bit_windows_python(
      venv_py_str, eff_os
  ):
    try:
      venv_dir.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
      return {
          "applicable": True,
          "has_pywin32": False,
          "attempted": True,
          "installed": False,
          "python_executable": _err_python_exe(),
          "managed_venv": venv_dir_str,
          "needs_restart": False,
          "error": sanitize_ssh_error_detail(
              f"Failed creating parent directory for {venv_dir_str}: {exc}"
          )[-400:],
      }
    clear_args = ["--clear"] if venv_dir.exists() else []
    if uv_bin:
      uv_venv_cmd = [
          uv_bin,
          "venv",
          "--no-config",
          *clear_args,
          "--python",
          base_py,
          venv_dir_str,
      ]
      create_proc, create_err = _run_step(uv_venv_cmd, "uv venv")
      if (
          create_err is not None
          or int(getattr(create_proc, "returncode", 1) or 0) != 0
      ):
        if deadline - time.monotonic() > 1.0:
          fb_clear_args = ["--clear"] if venv_dir.exists() else []
          fallback_cmd = [
              base_py,
              "-m",
              "venv",
              *fb_clear_args,
              "--without-pip",
              venv_dir_str,
          ]
          fb_proc, fb_err = _run_step(
              fallback_cmd, "python -m venv --without-pip"
          )
          if (
              fb_err is None
              and int(getattr(fb_proc, "returncode", 1) or 0) == 0
          ):
            create_proc, create_err = fb_proc, None
        if create_err is not None:
          return _finalize_err(create_err)
        if int(getattr(create_proc, "returncode", 1) or 0) != 0:
          _cleanup_new_venv()
          out_err = _decode_subprocess_output(
              getattr(create_proc, "stderr", "")
          ) or _decode_subprocess_output(getattr(create_proc, "stdout", ""))
          return {
              "applicable": True,
              "has_pywin32": False,
              "attempted": True,
              "installed": False,
              "exit_code": int(getattr(create_proc, "returncode", 1) or 1),
              "python_executable": _err_python_exe(),
              "managed_venv": venv_dir_str,
              "needs_restart": False,
              "error": (
                  sanitize_ssh_error_detail(out_err)[-400:]
                  or f"Failed to create managed venv at {venv_dir_str}."
              ),
          }
    else:
      venv_cmd = [base_py, "-m", "venv", *clear_args, venv_dir_str]
      create_proc, create_err = _run_step(venv_cmd, "python -m venv")
      if create_err is not None:
        return _finalize_err(create_err)
      if int(getattr(create_proc, "returncode", 1) or 0) != 0:
        _cleanup_new_venv()
        out_err = _decode_subprocess_output(
            getattr(create_proc, "stderr", "")
        ) or _decode_subprocess_output(getattr(create_proc, "stdout", ""))
        detail = sanitize_ssh_error_detail(out_err)[-220:]
        return {
            "applicable": True,
            "has_pywin32": False,
            "attempted": True,
            "installed": False,
            "exit_code": int(getattr(create_proc, "returncode", 1) or 1),
            "python_executable": _err_python_exe(),
            "managed_venv": venv_dir_str,
            "needs_restart": False,
            "error": (
                "Cannot bootstrap `pywin32` from this bundled/pip-less Python"
                " because neither `uv` nor `pip`/`ensurepip` is available."
                " Install `uv` (e.g. `winget install astral-sh.uv`) or"
                " standard 64-bit Python 3.12+ (with `pip`), then retry"
                " `gemcad_setup`."
                + (f" Detail: {detail}" if detail else "")
            ),
        }

  venv_cwd = _pip_subprocess_cwd(venv_py_str)
  venv_pip_cmd = [
      venv_py_str,
      "-m",
      "pip",
      "install",
      "--no-input",
      "--disable-pip-version-check",
      "--only-binary=:all:",
      "--quiet",
      "pywin32",
      "Pillow",
  ]
  if uv_bin:
    uv_pip_cmd = [
        uv_bin,
        "pip",
        "install",
        "--no-config",
        "--python",
        venv_py_str,
        "--only-binary=:all:",
        "--quiet",
        "pywin32",
        "Pillow",
    ]
    uv_proc, uv_err = _run_step(
        uv_pip_cmd, "uv pip install pywin32 Pillow", cwd_override=venv_cwd
    )
    proc, early_err = uv_proc, uv_err
    if early_err is not None or int(getattr(proc, "returncode", 1) or 0) != 0:
      if deadline - time.monotonic() > 1.0:
        pip_proc, pip_err = _run_step(
            venv_pip_cmd,
            "venv pip install pywin32 Pillow",
            cwd_override=venv_cwd,
        )
        if (
            pip_err is None
            and int(getattr(pip_proc, "returncode", 1) or 0) == 0
        ):
          proc, early_err = pip_proc, None
        else:
          pip_out = (
              _decode_subprocess_output(getattr(pip_proc, "stderr", ""))
              + "\n"
              + _decode_subprocess_output(getattr(pip_proc, "stdout", ""))
          ).lower()
          if "no module named pip" in pip_out:
            proc, early_err = uv_proc, uv_err
          elif pip_err is not None and uv_err is None:
            proc, early_err = pip_proc, pip_err
          elif pip_err is None and uv_err is not None:
            proc, early_err = uv_proc, uv_err
          else:
            proc, early_err = pip_proc, pip_err
  else:
    proc, early_err = _run_step(
        venv_pip_cmd, "venv pip install pywin32 Pillow", cwd_override=venv_cwd
    )
    if early_err is None and int(getattr(proc, "returncode", 1) or 0) != 0:
      pip_out = (
          _decode_subprocess_output(getattr(proc, "stderr", ""))
          + "\n"
          + _decode_subprocess_output(getattr(proc, "stdout", ""))
      ).lower()
      if "no module named pip" in pip_out:
        _cleanup_new_venv()
        return {
            "applicable": True,
            "has_pywin32": False,
            "attempted": True,
            "installed": False,
            "exit_code": int(getattr(proc, "returncode", 1) or 1),
            "python_executable": _err_python_exe(),
            "managed_venv": venv_dir_str,
            "needs_restart": False,
            "error": (
                f"Managed venv `{venv_dir_str}` has no `pip` module and `uv`"
                " is not installed. Install `uv` (e.g. `winget install"
                " astral-sh.uv`) or standard 64-bit Python 3.12+ (with `pip`),"
                " then retry `gemcad_setup`."
            ),
        }

  if early_err is not None:
    return _finalize_err(early_err)
  has_after = _probe_pythoncom_for_interpreter(
      venv_py_str, eff_os=eff_os, runner=runner, env=sanitized_env
  )
  rc = int(getattr(proc, "returncode", 1) or 0)
  out_err = _decode_subprocess_output(
      getattr(proc, "stderr", "")
  ) or _decode_subprocess_output(getattr(proc, "stdout", ""))
  sanitized_err = sanitize_ssh_error_detail(out_err)
  report: dict[str, Any] = {
      "applicable": True,
      "has_pywin32": has_after,
      "attempted": True,
      "installed": rc == 0 and has_after,
      "exit_code": rc,
      "python_executable": venv_py_str,
      "managed_venv": venv_dir_str,
      "needs_restart": bool(
          has_after and not _is_same_interpreter(venv_py_str)
      ),
  }
  if rc != 0 or not has_after:
    _cleanup_new_venv()
    report["python_executable"] = _err_python_exe()
    report["error"] = (
        sanitized_err[-400:]
        or f"Managed venv install of pywin32/Pillow exited with code {rc} (pythoncom still unavailable)."
    )
  return report


def ensure_local_windows_com_packages(
    *,
    auto_install: bool = False,
    python_exe: str = "",
    timeout_s: float = 120.0,
    os_name: str | None = None,
    run_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
  """Checks and optionally installs `pywin32` + `Pillow` for local Windows COM."""
  eff_os = os.name if os_name is None else os_name
  if eff_os != "nt":
    return {
        "applicable": False,
        "has_pywin32": False,
        "attempted": False,
        "installed": False,
    }
  runner = subprocess.run if run_fn is None else run_fn
  sanitized_env = _sanitized_pip_subprocess_env()
  explicit_py = (python_exe or "").strip()
  if explicit_py:
    eff_py = explicit_py
  elif _is_usable_64bit_windows_python(sys.executable or "", eff_os):
    eff_py = sys.executable
  else:
    eff_py = resolve_local_windows_python_exe(os_name=eff_os)
  with _PYWIN32_INSTALL_LOCK:
    has_pywin32 = _probe_pythoncom_for_interpreter(
        eff_py, eff_os=eff_os, runner=runner, env=sanitized_env
    )
    if has_pywin32:
      res_ok: dict[str, Any] = {
          "applicable": True,
          "has_pywin32": True,
          "attempted": False,
          "installed": False,
          "python_executable": eff_py,
      }
      if not _is_same_interpreter(eff_py):
        res_ok["needs_restart"] = True
      return res_ok

    is_bundled = _is_bundled_shared_python(eff_py)
    check_managed_venv = bool(
        eff_py
        and _is_usable_64bit_windows_python(eff_py, eff_os)
        and (
            is_bundled
            or (
                not _is_virtualenv_python(eff_py)
                and not os.environ.get("GEMCAD_PYTHON", "").strip()
            )
        )
    )
    if check_managed_venv:
      venv_dir, venv_py = _resolve_plugin_data_venv_paths(eff_os=eff_os)
      if (
          venv_dir is not None
          and venv_py is not None
          and venv_py.is_file()
          and _is_usable_64bit_windows_python(str(venv_py), eff_os)
          and _probe_pythoncom_for_interpreter(
              str(venv_py), eff_os=eff_os, runner=runner, env=sanitized_env
          )
      ):
        return {
            "applicable": True,
            "has_pywin32": True,
            "attempted": False,
            "installed": False,
            "python_executable": str(venv_py),
            "managed_venv": str(venv_dir),
            "needs_restart": not _is_same_interpreter(str(venv_py)),
        }

    if not auto_install:
      return {
          "applicable": True,
          "has_pywin32": False,
          "attempted": False,
          "installed": False,
          "python_executable": eff_py,
      }
    if not _is_usable_64bit_windows_python(eff_py, eff_os):
      return {
          "applicable": True,
          "has_pywin32": False,
          "attempted": False,
          "installed": False,
          "error": (
              "No valid absolute 64-bit Windows Python interpreter path"
              " available to install pywin32."
          ),
      }
    if os.environ.get("GEMCAD_REQUIRE_PIP_HASHES", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    ):
      return {
          "applicable": True,
          "has_pywin32": False,
          "attempted": False,
          "installed": False,
          "python_executable": eff_py,
          "error": (
              "Refusing to run unhashed pip install for pywin32/Pillow while"
              " GEMCAD_REQUIRE_PIP_HASHES is enabled. Install pywin32 and"
              " Pillow manually from a hash-pinned requirements lockfile."
          ),
      }
    in_venv = _is_virtualenv_python(eff_py)
    ext_managed = (
        not in_venv and not is_bundled and _is_externally_managed_python(eff_py)
    )
    uv_bin = _find_local_uv_binary(os_name=eff_os)
    deadline = time.monotonic() + max(5.0, float(timeout_s))

    if is_bundled:
      return _install_com_packages_into_managed_venv(
          base_py=eff_py,
          eff_os=eff_os,
          uv_bin=uv_bin,
          runner=runner,
          sanitized_env=sanitized_env,
          deadline=deadline,
      )

    def _build_pip_cmd(*, break_system_packages: bool = False) -> list[str]:
      pip_cmd = [
          eff_py,
          "-m",
          "pip",
          "install",
          "--no-input",
          "--disable-pip-version-check",
          "--only-binary=:all:",
      ]
      if not in_venv:
        pip_cmd.append("--user")
      if break_system_packages:
        pip_cmd.append("--break-system-packages")
      pip_cmd.extend(["--quiet", "pywin32", "Pillow"])
      return pip_cmd

    def _build_uv_cmd(*, break_system_packages: bool = False) -> list[str]:
      uv_cmd = [uv_bin, "pip", "install", "--no-config", "--python", eff_py]
      if not in_venv:
        uv_cmd.append("--system")
        if break_system_packages:
          uv_cmd.append("--break-system-packages")
      uv_cmd.extend(["--only-binary=:all:", "--quiet", "pywin32", "Pillow"])
      return uv_cmd

    base_run_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "cwd": _pip_subprocess_cwd(eff_py),
        "env": sanitized_env,
    }
    if eff_os == "nt":
      base_run_kwargs["creationflags"] = getattr(
          subprocess, "CREATE_NO_WINDOW", 0
      )

    def _run_install_attempt(
        attempt_cmd: list[str], label: str
    ) -> tuple[Any | None, dict[str, Any] | None]:
      remaining = max(1.0, deadline - time.monotonic())
      attempt_kwargs: dict[str, Any] = {**base_run_kwargs, "timeout": remaining}
      try:
        return runner(attempt_cmd, check=False, **attempt_kwargs), None
      except subprocess.TimeoutExpired as exc:
        msg, _ = format_subprocess_timeout_error(exc, label=label)
        return None, {
            "applicable": True,
            "has_pywin32": False,
            "attempted": True,
            "installed": False,
            "python_executable": eff_py,
            "error": sanitize_ssh_error_detail(msg)[-400:],
        }
      except OSError as exc:
        return None, {
            "applicable": True,
            "has_pywin32": False,
            "attempted": True,
            "installed": False,
            "python_executable": eff_py,
            "error": sanitize_ssh_error_detail(
                f"Failed installing pywin32/Pillow ({label}): {exc}"
            )[-400:],
        }

    tried_uv = False
    tried_break_sys = False
    if ext_managed and uv_bin:
      tried_uv = True
      uv_proc, uv_err = _run_install_attempt(
          _build_uv_cmd(break_system_packages=True),
          "uv pip install pywin32 Pillow",
      )
      proc, early_err = uv_proc, uv_err
      if early_err is not None or int(getattr(proc, "returncode", 1) or 0) != 0:
        if deadline - time.monotonic() > 1.0:
          tried_break_sys = True
          pip_proc, pip_err = _run_install_attempt(
              _build_pip_cmd(break_system_packages=True),
              "pip install --break-system-packages pywin32 Pillow",
          )
          pip_ok = (
              pip_err is None
              and int(getattr(pip_proc, "returncode", 1) or 0) == 0
          )
          if pip_ok:
            proc, early_err = pip_proc, None
          else:
            pip_out = (
                _decode_subprocess_output(getattr(pip_proc, "stderr", ""))
                + "\n"
                + _decode_subprocess_output(getattr(pip_proc, "stdout", ""))
            ).lower()
            if "no module named pip" in pip_out:
              # Preserve the real uv failure instead of masking it with
              # `No module named pip` on pip-less uv-managed Pythons.
              proc, early_err = uv_proc, uv_err
            elif pip_err is not None and uv_err is None:
              proc, early_err = pip_proc, pip_err
            elif pip_err is None and uv_err is not None:
              proc, early_err = uv_proc, uv_err
            else:
              proc, early_err = pip_proc, pip_err
    elif ext_managed:
      tried_break_sys = True
      proc, early_err = _run_install_attempt(
          _build_pip_cmd(break_system_packages=True),
          "pip install --break-system-packages pywin32 Pillow",
      )
    else:
      proc, early_err = _run_install_attempt(
          _build_pip_cmd(break_system_packages=False),
          "pip install pywin32 Pillow",
      )
      if early_err is None and int(getattr(proc, "returncode", 1) or 0) != 0:
        first_err = (
            _decode_subprocess_output(getattr(proc, "stderr", ""))
            + "\n"
            + _decode_subprocess_output(getattr(proc, "stdout", ""))
        ).lower()
        is_pep668 = "externally-managed-environment" in first_err
        is_no_pip = "no module named pip" in first_err
        if (
            is_no_pip
            and not in_venv
            and not os.environ.get("GEMCAD_PYTHON", "").strip()
            and deadline - time.monotonic() > 1.0
        ):
          return _install_com_packages_into_managed_venv(
              base_py=eff_py,
              eff_os=eff_os,
              uv_bin=uv_bin,
              runner=runner,
              sanitized_env=sanitized_env,
              deadline=deadline,
              prior_attempted=True,
          )
        if (is_pep668 or is_no_pip) and deadline - time.monotonic() > 1.0:
          uv_err: dict[str, Any] | None = None
          if uv_bin and not tried_uv:
            tried_uv = True
            uv_proc, uv_err = _run_install_attempt(
                _build_uv_cmd(break_system_packages=is_pep668),
                "uv pip install pywin32 Pillow",
            )
            if uv_err is None:
              proc = uv_proc
              early_err = None
            elif not is_pep668:
              early_err = uv_err
          if (
              is_pep668
              and not tried_break_sys
              and (
                  uv_err is not None
                  or early_err is not None
                  or int(getattr(proc, "returncode", 1) or 0) != 0
              )
          ):
            if deadline - time.monotonic() > 1.0:
              tried_break_sys = True
              proc, early_err = _run_install_attempt(
                  _build_pip_cmd(break_system_packages=True),
                  "pip install --break-system-packages pywin32 Pillow",
              )
            elif uv_err is not None:
              early_err = uv_err
    if early_err is not None:
      return early_err
    has_after = _probe_pythoncom_for_interpreter(
        eff_py, eff_os=eff_os, runner=runner, env=sanitized_env
    )
    rc = int(getattr(proc, "returncode", 1) or 0)
    out_err = _decode_subprocess_output(
        getattr(proc, "stderr", "")
    ) or _decode_subprocess_output(getattr(proc, "stdout", ""))
    sanitized_err = sanitize_ssh_error_detail(out_err)
    report: dict[str, Any] = {
        "applicable": True,
        "has_pywin32": has_after,
        "attempted": True,
        "installed": rc == 0 and has_after,
        "exit_code": rc,
        "python_executable": eff_py,
    }
    if has_after and not _is_same_interpreter(eff_py):
      report["needs_restart"] = True
    if rc != 0 or not has_after:
      report["error"] = (
          sanitized_err[-400:]
          or f"pip install pywin32 Pillow exited with code {rc} (pythoncom still unavailable)."
      )
    return report


def run_guided_setup(
    args: Mapping[str, Any] | None = None,
    *,
    explicit_config_path: str | None = None,
    **kwargs: Any,
) -> tuple[GemCadConfig, dict[str, Any]]:
  """Runs guided external setup and persists the resulting configuration.

  Args:
    args: Optional setup arguments such as `windows_host` or `default_backend`.
    explicit_config_path: Optional override path for saving `cad_config.json`.
    **kwargs: Ignored compatibility keyword arguments.

  Returns:
    Tuple of `(GemCadConfig, summary_dict)` describing the saved configuration.
  """
  del kwargs
  req = dict(args or {})
  cfg = load_gemcad_config(explicit_config_path)
  raw_backend = str(req.get("default_backend") or "").strip().lower()
  if raw_backend and raw_backend not in _ALLOWED_EXTERNAL_BACKENDS:
    return cfg, {
        "status": "error",
        "ok": False,
        "mode": "external",
        "error_code": "unsupported_backend",
        "error": (
            f"Unsupported default_backend {raw_backend!r}; choose from"
            " 'local' or 'windows'."
        ),
    }
  raw_win_host = str(
      req.get("windows_host") or req.get("workstation") or ""
  ).strip()
  if raw_win_host:
    try:
      safe_host = _validate_host_selector(raw_win_host)
    except ValueError as err:
      return cfg, {
          "status": "error",
          "ok": False,
          "mode": "external",
          "error_code": "invalid_windows_host",
          "error": str(err),
      }
    cfg.windows_host = safe_host
    cfg.default_backend = "windows"
    cfg.configured = True
  elif raw_backend:
    cfg.default_backend = raw_backend
  elif os.name == "nt":
    cfg.default_backend = "windows"
    cfg.is_local_windows = True
    cfg.configured = True
  save_gemcad_config(cfg, explicit_config_path)
  auto_install_py_deps = bool(
      req.get("auto_install_py_deps") or req.get("install_missing_packages")
  )
  com_deps = ensure_local_windows_com_packages(
      auto_install=auto_install_py_deps
  )
  next_steps = [
      (
          "Open an interactive 3D demo right away with"
          " `gemcad_viewer_open(path_or_demo='robotic_actuator_assembly')`."
      ),
      (
          "For zero-license parametric 3D CAD, run"
          " `gemcad_setup(adapter='opensource',"
          " install_missing_packages=True, skip_apt=True)`."
      ),
      (
          "For cloud CAD/PLM/COTS APIs, configure credentials securely via"
          " `gemcad_service_connectors(action='list_presets')`."
      ),
  ]
  if com_deps.get("applicable") and not com_deps.get("has_pywin32"):
    eff_py_for_hint = str(com_deps.get("python_executable") or sys.executable)
    manual_cmd = build_pywin32_install_command_hint(eff_py_for_hint)
    if auto_install_py_deps:
      next_steps.insert(
          0,
          "Install `pywin32` and `Pillow` manually into the active Python"
          f" environment (`{manual_cmd}`) and retry.",
      )
    else:
      next_steps.insert(
          0,
          "For local Windows SolidWorks/Inventor/CATIA COM automation, run"
          " `gemcad_setup(adapter='solidworks', auto_install_py_deps=True)`"
          f" (or `{manual_cmd}`).",
      )
  elif com_deps.get("applicable") and com_deps.get("needs_restart"):
    venv_py_label = str(com_deps.get("python_executable") or "").strip()
    next_steps.insert(
        0,
        "Reload or restart the CAD MCP server (and any already-running local"
        " CAD worker daemons) so it switches to the managed Python venv with"
        " `pywin32` installed"
        + (f" (`{venv_py_label}`)" if venv_py_label else "")
        + " before retrying local Windows COM tools.",
    )
  pywin32_failed = bool(
      auto_install_py_deps
      and com_deps.get("applicable")
      and not com_deps.get("has_pywin32")
  )
  summary: dict[str, Any] = {
      "status": "error" if pywin32_failed else "ok",
      "ok": not pywin32_failed,
      "mode": "external",
      "platform": sys.platform,
      "default_backend": cfg.default_backend,
      "config_path": str(resolve_config_path(explicit_config_path)),
      "next_steps": next_steps,
  }
  if pywin32_failed:
    summary["error_code"] = "pywin32_install_failed"
    summary["error"] = (
        str(com_deps.get("error") or "").strip()
        or "Failed to install pywin32/Pillow for local Windows COM."
    )
  if com_deps.get("applicable"):
    summary["has_pywin32"] = bool(com_deps.get("has_pywin32"))
    if com_deps.get("needs_restart"):
      summary["needs_restart"] = True
    if (
        com_deps.get("attempted")
        or com_deps.get("error")
        or com_deps.get("needs_restart")
    ):
      summary["pywin32_setup"] = com_deps
  return cfg, summary
