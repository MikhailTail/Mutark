"""Dynamic user-configured REST/GraphQL service connector engine for GemCAD.

Persists connector metadata (never raw secrets) in
`${PLUGIN_DATA}/connectors.json`,
resolves credentials via `secret_store`, enforces SSRF and response/timeout
guardrails, and redacts all secrets from responses and error strings.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import dataclasses
import errno
import http.client
import ipaddress
import json
import os
import pathlib
import re
import socket
import ssl
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

import secret_store
import secret_vault_app

MAX_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
MAX_TIMEOUT_S = 30.0
DEFAULT_TIMEOUT_S = 15.0
MIN_TIMEOUT_S = 0.5
PRIVATE_NETWORK_ALLOWLIST_ENV = "GEMCAD_PRIVATE_NETWORK_ALLOWLIST"
PRIVATE_NETWORK_ALLOWLIST_FILENAME = "private_network_allowlist.json"
CONNECTOR_ALLOWED_ORIGINS_ENV = "GEMCAD_CONNECTOR_ALLOWED_ORIGINS"
_CONNECTOR_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
_VALID_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9!#$%&'*+.^_`|~-]+$")
_FORBIDDEN_REQUEST_HEADERS = frozenset({
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "keep-alive",
    "te",
    "trailer",
    "upgrade",
    "proxy-authorization",
    "proxy-connection",
})
_ALLOWED_HTTP_METHODS = frozenset({
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
})
_ALLOWED_AUTH_TYPES = frozenset({
    "bearer",
    "api_key_header",
    "api_key_query",
    "basic",
    "oauth2_client_credentials",
    "none",
})
_FORBIDDEN_CONFIG_KEYS = frozenset({
    "secret",
    "secret_value",
    "api_key",
    "apikey",
    "token",
    "access_token",
    "password",
    "client_secret",
    "private_key",
})
_METADATA_HOSTNAMES = frozenset({
    "metadata.google.internal",
    "metadata.goog",
    "metadata",
    "instance-data",
    "instance-data.ec2.internal",
    "169.254.169.254",
    "169.254.170.2",
    "fd00:ec2::254",
    "100.100.100.200",
})
_METADATA_NETWORKS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("fd00:ec2::254/128"),
    ipaddress.ip_network("100.100.100.200/32"),
)
_CGNAT_NETWORK = ipaddress.ip_network("100.64.0.0/10")
_DEFAULT_SOCKET_TIMEOUT: Any = getattr(socket, "_GLOBAL_DEFAULT_TIMEOUT", None)


class ConnectorError(RuntimeError):
  """Raised for connector configuration, SSRF, or execution errors."""


class MissingSecretError(ConnectorError):
  """Raised when a configured connector is missing stored OS-keychain credentials."""

  def __init__(
      self,
      message: str,
      *,
      connector_name: str = "",
      missing_refs: Sequence[str] = (),
  ) -> None:
    super().__init__(message)
    self.connector_name = connector_name
    self.missing_refs = tuple(missing_refs)


class SsrfBlockedError(ConnectorError):
  """Raised when a target URL violates SSRF or transport policy."""


class SecretOriginError(ConnectorError):
  """Raised when a connector secret fails namespace or origin-binding checks.

  Attributes:
    error_code: Machine-readable error code describing the binding failure.
    connector_name: Normalized connector name associated with the request.
    secret_ref: Normalized logical secret key that failed verification.
    target_origin: Canonical `scheme://host:port` origin of the target URL.
    bound_origin: Canonical origin currently bound to `secret_ref`, if any.
  """

  def __init__(
      self,
      message: str,
      *,
      error_code: str = "secret_origin_unapproved",
      connector_name: str = "",
      secret_ref: str = "",
      target_origin: str = "",
      bound_origin: str = "",
  ) -> None:
    """Initializes the instance.

    Args:
      message: Human-readable error message.
      error_code: Machine-readable error code for the failure.
      connector_name: Normalized connector name associated with the request.
      secret_ref: Normalized logical secret key that failed verification.
      target_origin: Canonical `scheme://host:port` origin of the target URL.
      bound_origin: Canonical origin currently bound to `secret_ref`, if any.
    """
    super().__init__(message)
    self.error_code = error_code
    self.connector_name = connector_name
    self.secret_ref = secret_ref
    self.target_origin = target_origin
    self.bound_origin = bound_origin


@dataclasses.dataclass(frozen=True)
class ConnectorPreset:
  """Built-in external-clean service connector preset."""

  preset_id: str
  display_name: str
  category: str
  base_url: str
  auth_type: str
  protocol: str = "rest"
  requires_base_url: bool = False
  supports_private_network: bool = False
  auth_header: str = ""
  auth_query_param: str = ""
  health_path: str = ""
  token_url: str = ""
  default_headers: tuple[tuple[str, str], ...] = ()
  required_secret_slots: tuple[str, ...] = ("token",)
  description: str = ""

  def to_dict(self) -> dict[str, Any]:
    return {
        "preset": self.preset_id,
        "display_name": self.display_name,
        "category": self.category,
        "base_url": self.base_url,
        "auth_type": self.auth_type,
        "protocol": self.protocol,
        "requires_base_url": self.requires_base_url,
        "supports_private_network": self.supports_private_network,
        "auth_header": self.auth_header,
        "auth_query_param": self.auth_query_param,
        "health_path": self.health_path,
        "token_url": self.token_url,
        "default_headers": dict(self.default_headers),
        "required_secret_slots": list(self.required_secret_slots),
        "description": self.description,
    }


CONNECTOR_PRESETS: dict[str, ConnectorPreset] = {
    "onshape": ConnectorPreset(
        preset_id="onshape",
        display_name="Onshape REST API v10",
        category="cloud_cad",
        base_url="https://cad.onshape.com/api/v10",
        auth_type="basic",
        health_path="/users/sessioninfo",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("access_key", "secret_key"),
        description="PTC Onshape cloud CAD documents, assemblies, and BOMs.",
    ),
    "autodesk_aps": ConnectorPreset(
        preset_id="autodesk_aps",
        display_name="Autodesk Platform Services (APS)",
        category="cloud_cad",
        base_url="https://developer.api.autodesk.com",
        auth_type="bearer",
        token_url="https://developer.api.autodesk.com/authentication/v2/token",
        health_path="/project/v1/hubs",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "Autodesk Platform Services Data Management and Model Derivative"
            " APIs."
        ),
    ),
    "arena_plm": ConnectorPreset(
        preset_id="arena_plm",
        display_name="Arena PLM REST API",
        category="plm",
        base_url="https://api.arenasolutions.com/v1",
        auth_type="api_key_header",
        auth_header="arena_session_id",
        health_path="/items?limit=1",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("session_id",),
        description="PTC Arena cloud PLM items, BOMs, revisions, and ECOs.",
    ),
    "windchill": ConnectorPreset(
        preset_id="windchill",
        display_name="PTC Windchill OData/REST",
        category="plm",
        base_url="",
        auth_type="basic",
        requires_base_url=True,
        supports_private_network=True,
        health_path="/v6/ProdMgmt/$metadata",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("password",),
        description=(
            "User-supplied Windchill PLM OData/WRS endpoint (cloud or on-prem)."
        ),
    ),
    "teamcenter": ConnectorPreset(
        preset_id="teamcenter",
        display_name="Siemens Teamcenter REST",
        category="plm",
        base_url="",
        auth_type="bearer",
        requires_base_url=True,
        supports_private_network=True,
        health_path="/RestServices/Core-2011-06-Session/getTCSessionInfo",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "User-supplied Siemens Teamcenter Active Workspace / SOA REST"
            " endpoint."
        ),
    ),
    "digikey": ConnectorPreset(
        preset_id="digikey",
        display_name="DigiKey Product Information API",
        category="cots_supply_chain",
        base_url="https://api.digikey.com",
        auth_type="bearer",
        token_url="https://api.digikey.com/v1/oauth2/token",
        health_path="/products/v4/search/categories",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "DigiKey live pricing, stock, parametric search, and datasheets."
        ),
    ),
    "mouser": ConnectorPreset(
        preset_id="mouser",
        display_name="Mouser Search API v1",
        category="cots_supply_chain",
        base_url="https://api.mouser.com/api/v1",
        auth_type="api_key_query",
        auth_query_param="apiKey",
        health_path="/search/manufacturerlist",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("api_key",),
        description=(
            "Mouser electronic component search, stock, and manufacturer"
            " metadata."
        ),
    ),
    "nexar_octopart": ConnectorPreset(
        preset_id="nexar_octopart",
        display_name="Nexar / Octopart GraphQL API",
        category="cots_supply_chain",
        base_url="https://api.nexar.com/graphql",
        auth_type="bearer",
        protocol="graphql",
        health_path="",
        default_headers=(
            ("Accept", "application/json"),
            ("Content-Type", "application/json"),
        ),
        required_secret_slots=("token",),
        description=(
            "Nexar / Octopart GraphQL API for supply chain, lifecycle, and CAD"
            " links."
        ),
    ),
    "github": ConnectorPreset(
        preset_id="github",
        display_name="GitHub REST API",
        category="scm",
        base_url="https://api.github.com",
        auth_type="bearer",
        health_path="/rate_limit",
        default_headers=(
            ("Accept", "application/vnd.github+json"),
            ("X-GitHub-Api-Version", "2022-11-28"),
        ),
        required_secret_slots=("token",),
        description=(
            "GitHub repositories, releases, issues, and hardware CAD assets."
        ),
    ),
    "gitlab": ConnectorPreset(
        preset_id="gitlab",
        display_name="GitLab REST API v4",
        category="scm",
        base_url="https://gitlab.com/api/v4",
        auth_type="api_key_header",
        auth_header="PRIVATE-TOKEN",
        supports_private_network=True,
        health_path="/version",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "GitLab.com or self-hosted GitLab repositories and CAD libraries."
        ),
    ),
    "grab_cad_custom": ConnectorPreset(
        preset_id="grab_cad_custom",
        display_name="GrabCAD / Custom CAD Portal API",
        category="cad_library",
        base_url="",
        auth_type="bearer",
        requires_base_url=True,
        supports_private_network=False,
        health_path="",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "Custom GrabCAD Workbench / CAD asset portal HTTP endpoint."
        ),
    ),
    "custom_http": ConnectorPreset(
        preset_id="custom_http",
        display_name="Generic Custom REST/GraphQL Connector",
        category="custom",
        base_url="",
        auth_type="bearer",
        requires_base_url=True,
        supports_private_network=True,
        health_path="",
        default_headers=(("Accept", "application/json"),),
        required_secret_slots=("token",),
        description=(
            "User-defined REST or GraphQL engineering service integration."
        ),
    ),
}


def normalize_connector_name(name: str) -> str:
  """Validates and normalizes a connector instance identifier."""
  cleaned = str(name or "").strip().lower()
  if (
      not cleaned
      or ".." in cleaned
      or not _CONNECTOR_NAME_RE.fullmatch(cleaned)
  ):
    raise ConnectorError(
        "Invalid connector name: expected 1-64 lowercase characters matching"
        " [a-z0-9_.-] without '..'."
    )
  return cleaned


def _parse_connector_secret_key(key: str) -> tuple[str, str] | None:
  """Parses `connector.<name>.<slot>` into `(name, slot)` or `None`."""
  try:
    norm_key = secret_store.normalize_secret_key(key)
  except ValueError:
    return None
  prefix = "connector."
  if not norm_key.startswith(prefix):
    return None
  rest = norm_key[len(prefix) :]
  raw_name, sep, slot = rest.rpartition(".")
  if not sep or not slot or "." in slot:
    return None
  try:
    norm_name = normalize_connector_name(raw_name)
  except ConnectorError:
    return None
  return norm_name, slot


def _is_connector_owned_secret_key(connector_name: str, key: str) -> bool:
  """Returns True iff `key` strictly belongs to `connector.<name>.<slot>`."""
  try:
    norm_name = normalize_connector_name(connector_name)
  except ConnectorError:
    return False
  parsed = _parse_connector_secret_key(key)
  return parsed is not None and parsed[0] == norm_name


def _env_collision_token(name: str) -> str:
  """Maps a connector name to the env-var token segment used by secret_store."""
  return re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")


def _validate_auth_header_name(auth_header: str) -> None:
  """Validates a custom `auth_header` name against routing/framing abuses."""
  if not auth_header:
    return
  if (
      not _VALID_HEADER_NAME_RE.fullmatch(auth_header)
      or auth_header.lower() in _FORBIDDEN_REQUEST_HEADERS
  ):
    raise ConnectorError(f"Invalid or forbidden auth_header {auth_header!r}.")


def _validate_auth_query_param(auth_query_param: str) -> None:
  """Validates a custom `auth_query_param` name."""
  if not auth_query_param:
    return
  if any(
      ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F
      for ch in auth_query_param
  ):
    raise ConnectorError(f"Invalid auth_query_param {auth_query_param!r}.")


def _safe_origin(url: str) -> str:
  """Returns canonical `scheme://host:port` for `url`, or empty string."""
  cleaned = str(url or "").strip()
  if not cleaned:
    return ""
  try:
    return secret_store.origin_from_url(cleaned)
  except ValueError:
    return ""


def load_connector_allowed_origins(
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
  """Loads out-of-band approved connector origins from env for env-var secrets.

  Reads comma-separated bare origins (`https://host[:port]`) from
  `GEMCAD_CONNECTOR_ALLOWED_ORIGINS`.

  Args:
    env: Optional environment mapping override (defaults to `os.environ`).

  Returns:
    Deduplicated tuple of canonical `scheme://host:port` origin strings.

  Raises:
    ConnectorError: If any entry is malformed.
  """
  eff_env = os.environ if env is None else env
  raw = str(eff_env.get(CONNECTOR_ALLOWED_ORIGINS_ENV) or "").strip()
  if not raw:
    return ()
  origins: list[str] = []
  seen: set[str] = set()
  for item in raw.split(","):
    token = item.strip()
    if not token:
      continue
    try:
      norm = secret_store.normalize_origin(token)
    except ValueError as exc:
      raise ConnectorError(
          f"Invalid origin {token!r} in {CONNECTOR_ALLOWED_ORIGINS_ENV}: {exc}"
      ) from exc
    if norm not in seen:
      seen.add(norm)
      origins.append(norm)
  return tuple(origins)


def _is_truthy_delete_flag(raw_value: Any) -> bool:
  """Returns True if a caller passed a truthy `delete_secrets` flag."""
  if isinstance(raw_value, bool):
    return raw_value
  if isinstance(raw_value, (int, float)):
    return raw_value != 0
  if isinstance(raw_value, str):
    return raw_value.strip().lower() in ("1", "true", "yes", "on")
  return bool(raw_value)


def _unwrap_ip(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
  if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
    return addr.ipv4_mapped
  return addr


def _parse_ip_address(
    raw_ip: str,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
  """Parses and unwraps an IPv4/IPv6 address string."""
  cleaned = raw_ip.strip().strip("[]").split("%", 1)[0]
  return _unwrap_ip(ipaddress.ip_address(cleaned))


def _is_private_ip_address(
    addr: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
  """Returns True when `addr` is loopback, RFC1918/ULA, reserved, or CGNAT."""
  unwrapped = _unwrap_ip(addr)
  return (
      unwrapped.is_loopback
      or unwrapped.is_private
      or unwrapped.is_reserved
      or (
          isinstance(unwrapped, ipaddress.IPv4Address)
          and unwrapped in _CGNAT_NETWORK
      )
  )


def _sensitive_header_names(auth_header: str = "") -> frozenset[str]:
  """Returns lowercased sensitive header names including custom auth headers."""
  names = set(secret_store.SENSITIVE_HEADER_NAMES)
  names.update({"authorization", "cookie", "proxy-authorization"})
  clean_auth_header = auth_header.strip().lower()
  if clean_auth_header:
    names.add(clean_auth_header)
  return frozenset(names)


def _url_origin(parsed: urllib.parse.ParseResult) -> tuple[str, str, int]:
  """Returns normalized `(scheme, hostname, effective_port)` origin tuple."""
  scheme = parsed.scheme.lower()
  hostname = (parsed.hostname or "").strip().lower().rstrip(".")
  port = parsed.port or (443 if scheme == "https" else 80)
  return (scheme, hostname, port)


def _normalize_allowlist_entry(raw_entry: str) -> str:
  """Normalizes an out-of-band private-network allowlist entry."""
  cleaned = str(raw_entry or "").strip().lower().rstrip(".")
  if "/" not in cleaned and cleaned.startswith("[") and cleaned.endswith("]"):
    cleaned = cleaned[1:-1]
  return cleaned


def load_private_network_allowlist(
    *,
    data_dir: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
  """Loads the out-of-band user-controlled private-network host allowlist.

  Reads entries from two out-of-band sources (neither writable via MCP tools):
    1. `GEMCAD_PRIVATE_NETWORK_ALLOWLIST` env var (comma-separated hosts/CIDRs).
    2. `${GEMCAD_DATA_DIR}/private_network_allowlist.json`
       (`{"allowed_hosts": [...]}`).

  Args:
    data_dir: Optional data directory override for `private_network_allowlist`.
    env: Optional environment mapping override (defaults to `os.environ`).

  Returns:
    Deduplicated tuple of normalized allowlist host/wildcard/CIDR entries.

  Raises:
    ConnectorError: If `private_network_allowlist.json` exists but is malformed.
  """
  eff_env = os.environ if env is None else env
  entries: list[str] = []
  seen: set[str] = set()

  def _add_entry(raw: str) -> None:
    norm = _normalize_allowlist_entry(raw)
    if norm and norm not in seen:
      seen.add(norm)
      entries.append(norm)

  raw_env = str(eff_env.get(PRIVATE_NETWORK_ALLOWLIST_ENV) or "").strip()
  if raw_env:
    for item in raw_env.split(","):
      _add_entry(item)

  resolved_dir = (
      pathlib.Path(data_dir)
      if data_dir is not None
      else secret_store.resolve_data_dir(env=eff_env)
  )
  allowlist_path = resolved_dir / PRIVATE_NETWORK_ALLOWLIST_FILENAME
  if allowlist_path.is_file():
    try:
      data = json.loads(allowlist_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      raise ConnectorError(
          f"Failed to read private network allowlist at {allowlist_path}: {exc}"
      ) from exc
    if not isinstance(data, Mapping):
      raise ConnectorError(
          f"Invalid private network allowlist at {allowlist_path}: expected a"
          " JSON object with an 'allowed_hosts' list."
      )
    raw_hosts = data.get("allowed_hosts")
    if raw_hosts is not None:
      if not isinstance(raw_hosts, list):
        raise ConnectorError(
            f"Invalid private network allowlist at {allowlist_path}:"
            " 'allowed_hosts' must be a JSON list of strings."
        )
      for item in raw_hosts:
        if not isinstance(item, str):
          raise ConnectorError(
              f"Invalid private network allowlist at {allowlist_path}: every"
              " entry in 'allowed_hosts' must be a string."
          )
        _add_entry(item)

  return tuple(entries)


def _host_matches_allowlist_entry(hostname: str, entry: str) -> bool:
  """Returns True if `hostname` matches an exact, wildcard, or CIDR entry."""
  norm_host = _normalize_allowlist_entry(hostname)
  norm_entry = _normalize_allowlist_entry(entry)
  if not norm_host or not norm_entry or norm_entry in ("*", "*."):
    return False
  if norm_host == norm_entry:
    return True
  if norm_entry.startswith("*."):
    suffix = norm_entry[2:]
    if not suffix or "*" in suffix:
      return False
    try:
      _parse_ip_address(norm_host)
      return False
    except ValueError:
      pass
    return norm_host.endswith(f".{suffix}") and len(norm_host) > len(suffix) + 1
  if "/" in norm_entry:
    try:
      net = ipaddress.ip_network(norm_entry, strict=False)
      host_ip = _parse_ip_address(norm_host)
    except ValueError:
      return False
    if net.prefixlen == 0:
      return False
    return host_ip.version == net.version and host_ip in net
  try:
    return _parse_ip_address(norm_host) == _parse_ip_address(norm_entry)
  except ValueError:
    return False


def is_host_in_private_allowlist(
    hostname: str, allowlist: Sequence[str]
) -> bool:
  """Returns True when `hostname` matches any out-of-band allowlist entry."""
  return any(
      _host_matches_allowlist_entry(hostname, entry) for entry in allowlist
  )


def _check_ip_allowed(raw_ip: str, *, allow_private_network: bool) -> None:
  """Validates an IP literal or resolved address against SSRF policies."""
  addr = _parse_ip_address(raw_ip)
  for meta_net in _METADATA_NETWORKS:
    if addr in meta_net:
      raise SsrfBlockedError(
          f"Blocked cloud metadata or link-local IP address ({addr})."
      )
  if addr.is_link_local:
    raise SsrfBlockedError(f"Blocked link-local IP address ({addr}).")
  if addr.is_unspecified or addr.is_multicast:
    raise SsrfBlockedError(
        f"Blocked unspecified or multicast IP address ({addr})."
    )
  if not allow_private_network:
    if addr.is_loopback:
      raise SsrfBlockedError(
          f"Blocked loopback IP address ({addr}); add the host to the"
          " out-of-band private-network allowlist and set"
          " allow_private_network=True for local on-prem services."
      )
    if _is_private_ip_address(addr):
      raise SsrfBlockedError(
          f"Blocked private/RFC1918/ULA IP address ({addr}); add the host to"
          " the out-of-band private-network allowlist and set"
          " allow_private_network=True for on-prem services."
      )


def _default_resolve_host(hostname: str, port: int) -> list[str]:
  """Resolves `hostname` to unique IP address strings."""
  infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
  ips: list[str] = []
  seen: set[str] = set()
  for _, _, _, _, sockaddr in infos:
    ip_str = str(sockaddr[0])
    if ip_str not in seen:
      seen.add(ip_str)
      ips.append(ip_str)
  return ips


def _validate_permanent_url_policy(url: str, *, allow_http: bool) -> tuple[
    urllib.parse.ParseResult,
    str,
    ipaddress.IPv4Address | ipaddress.IPv6Address | None,
]:
  """Enforces permanent scheme, credential, metadata, and link-local rules."""
  raw_url = str(url or "").strip()
  if not raw_url:
    raise SsrfBlockedError("URL must be non-empty.")
  parsed = urllib.parse.urlparse(raw_url)
  scheme = parsed.scheme.lower()
  if scheme not in ("http", "https"):
    raise SsrfBlockedError(
        f"Blocked unsupported URL scheme {scheme!r}; only https (or http with"
        " allow_private_network=True) is permitted."
    )
  if scheme == "http" and not allow_http:
    raise SsrfBlockedError(
        "Plaintext http:// is blocked by default; use https:// or add the host"
        " to the out-of-band private-network allowlist with"
        " allow_private_network=True."
    )
  if (
      parsed.username is not None
      or parsed.password is not None
      or "@" in parsed.netloc
      or "\\" in parsed.netloc
  ):
    raise SsrfBlockedError(
        "Embedded credentials or backslashes in URL authority are forbidden;"
        " store credentials in the local OS keychain via"
        " `gemcad_manage_secrets` or GEMCAD_SECRET_* environment variables."
    )
  hostname = (parsed.hostname or "").strip().lower().rstrip(".")
  if not hostname:
    raise SsrfBlockedError("URL is missing a valid hostname.")
  if hostname in _METADATA_HOSTNAMES:
    raise SsrfBlockedError(f"Blocked cloud metadata hostname {hostname!r}.")

  literal_addr: ipaddress.IPv4Address | ipaddress.IPv6Address | None
  try:
    literal_addr = _parse_ip_address(hostname)
  except ValueError:
    literal_addr = None

  if literal_addr is not None:
    # Always enforce permanent metadata/link-local/unspecified/multicast blocks.
    _check_ip_allowed(str(literal_addr), allow_private_network=True)
  return parsed, hostname, literal_addr


def validate_and_resolve_target_url(
    url: str,
    *,
    allow_private_network: bool = False,
    resolve_dns: bool = False,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    private_network_allowlist: Sequence[str] | None = None,
) -> tuple[urllib.parse.ParseResult, tuple[str, ...]]:
  """Validates scheme, host, and IP constraints and returns pinned IP literals.

  Args:
    url: Target HTTP/HTTPS URL to validate.
    allow_private_network: Whether out-of-band allowlisted RFC1918/loopback/ULA/
      `.internal` targets and `http://` are permitted (cloud metadata and
      link-local targets remain ALWAYS blocked).
    resolve_dns: When True, resolves non-IP hostnames and validates every
      resolved IP address.
    resolve_host_fn: Optional DNS resolver hook `(hostname, port) -> list[str]`.
    private_network_allowlist: Out-of-band approved private-network host/CIDR
      entries. When `None`, defaults to an empty allowlist (fail closed).

  Returns:
    Tuple of `(parsed_url, pinned_ips)` where `pinned_ips` contains validated
    canonical IP literals for direct dialing (empty only when `resolve_dns` is
    False and the target host is not an IP literal).

  Raises:
    SsrfBlockedError: If the URL violates scheme, metadata, allowlist, or
      network policy.
    ConnectorError: If DNS resolution fails or returns no addresses.
  """
  parsed, hostname, literal_addr = _validate_permanent_url_policy(
      url, allow_http=allow_private_network
  )
  scheme = parsed.scheme.lower()
  effective_allowlist = (
      () if private_network_allowlist is None else private_network_allowlist
  )
  is_private_hostname = (
      hostname == "localhost"
      or hostname.endswith(".localhost")
      or hostname.endswith(".internal")
  )
  if is_private_hostname and not allow_private_network:
    raise SsrfBlockedError(
        f"Blocked loopback or internal hostname {hostname!r}; add it to the"
        " out-of-band private-network allowlist and set"
        " allow_private_network=True for local/on-prem services."
    )

  pinned_ips: list[str] = []
  is_private_ip_literal = False
  if literal_addr is not None:
    norm_literal = str(literal_addr)
    _check_ip_allowed(norm_literal, allow_private_network=allow_private_network)
    is_private_ip_literal = _is_private_ip_address(literal_addr)
    pinned_ips.append(norm_literal)

  needs_private = (
      scheme == "http" or is_private_hostname or is_private_ip_literal
  )
  if needs_private and allow_private_network:
    if not is_host_in_private_allowlist(hostname, effective_allowlist):
      raise SsrfBlockedError(
          f"Blocked private-network host {hostname!r}: host is not in the"
          " out-of-band private-network allowlist"
          f" ({PRIVATE_NETWORK_ALLOWLIST_FILENAME} or"
          f" {PRIVATE_NETWORK_ALLOWLIST_ENV})."
      )

  if resolve_dns and literal_addr is None:
    port = parsed.port or (443 if scheme == "https" else 80)
    resolver = (
        _default_resolve_host if resolve_host_fn is None else resolve_host_fn
    )
    try:
      resolved_ips = resolver(hostname, port)
    except OSError as exc:
      raise ConnectorError(
          f"DNS lookup failed for {hostname!r}: {exc}"
      ) from exc
    if not resolved_ips:
      raise ConnectorError(
          f"DNS lookup returned no addresses for {hostname!r}."
      )
    has_private_resolved_ip = False
    seen_ips: set[str] = set()
    for ip_str in resolved_ips:
      try:
        resolved_addr = _parse_ip_address(ip_str)
      except ValueError as exc:
        raise SsrfBlockedError(
            f"DNS lookup returned invalid IP address {ip_str!r} for"
            f" {hostname!r}."
        ) from exc
      norm_ip = str(resolved_addr)
      _check_ip_allowed(norm_ip, allow_private_network=allow_private_network)
      if _is_private_ip_address(resolved_addr):
        has_private_resolved_ip = True
      if norm_ip not in seen_ips:
        seen_ips.add(norm_ip)
        pinned_ips.append(norm_ip)
    if has_private_resolved_ip and allow_private_network:
      if not is_host_in_private_allowlist(hostname, effective_allowlist):
        raise SsrfBlockedError(
            f"Blocked host {hostname!r} resolving to private IP: host is not in"
            " the out-of-band private-network allowlist"
            f" ({PRIVATE_NETWORK_ALLOWLIST_FILENAME} or"
            f" {PRIVATE_NETWORK_ALLOWLIST_ENV})."
        )

  return parsed, tuple(pinned_ips)


def validate_target_url(
    url: str,
    *,
    allow_private_network: bool = False,
    resolve_dns: bool = False,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    private_network_allowlist: Sequence[str] | None = None,
) -> urllib.parse.ParseResult:
  """Validates scheme, host, and IP constraints to prevent SSRF.

  Args:
    url: Target HTTP/HTTPS URL to validate.
    allow_private_network: Whether out-of-band allowlisted private targets and
      `http://` are permitted (metadata/link-local targets remain ALWAYS
      blocked).
    resolve_dns: When True, resolves non-IP hostnames and validates every
      resolved IP address.
    resolve_host_fn: Optional DNS resolver hook `(hostname, port) -> list[str]`.
    private_network_allowlist: Optional out-of-band approved private-network
      hosts/CIDRs (defaults to empty when `None`).

  Returns:
    Parsed `urllib.parse.ParseResult`.

  Raises:
    SsrfBlockedError: If the URL violates scheme, metadata, allowlist, or
      network policy.
    ConnectorError: If DNS resolution fails or returns no addresses.
  """
  parsed, _ = validate_and_resolve_target_url(
      url,
      allow_private_network=allow_private_network,
      resolve_dns=resolve_dns,
      resolve_host_fn=resolve_host_fn,
      private_network_allowlist=private_network_allowlist,
  )
  return parsed


def _join_connector_url(
    base_url: str,
    rel_path: str = "",
    query_params: Mapping[str, Any] | None = None,
) -> str:
  """Safely joins `rel_path` and `query_params` onto `base_url`."""
  clean_base = base_url.strip().rstrip("/")
  clean_path = str(rel_path or "").strip()
  if clean_path:
    if "://" in clean_path or clean_path.startswith("//"):
      raise SsrfBlockedError(
          "Relative `path` must not specify a scheme or host override."
      )
    if not clean_path.startswith("/") and not clean_path.startswith("?"):
      clean_path = "/" + clean_path
    full_url = f"{clean_base}{clean_path}"
  else:
    full_url = clean_base

  if query_params:
    parsed = urllib.parse.urlparse(full_url)
    existing = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    for k, v in query_params.items():
      if v is None:
        continue
      existing.append((str(k), str(v)))
    new_query = urllib.parse.urlencode(existing)
    full_url = urllib.parse.urlunparse(parsed._replace(query=new_query))
  return full_url


class _PinnedRequest(urllib.request.Request):
  """`urllib.request.Request` carrying pre-validated pinned IP literals."""

  def __init__(
      self,
      url: str,
      data: Any = None,
      headers: Mapping[str, str] | None = None,
      origin_req_host: str | None = None,
      unverifiable: bool = False,
      method: str | None = None,
      *,
      pinned_ips: Sequence[str] = (),
  ) -> None:
    """Initializes a pinned HTTP request."""
    super().__init__(
        url,
        data=data,
        headers=dict(headers or {}),
        origin_req_host=origin_req_host,
        unverifiable=unverifiable,
        method=method,
    )
    self.pinned_ips: tuple[str, ...] = tuple(pinned_ips)


def _create_numeric_connection(
    address: tuple[str, int],
    timeout: Any = _DEFAULT_SOCKET_TIMEOUT,
    source_address: tuple[str, int] | None = None,
) -> socket.socket:
  """Opens a TCP socket strictly to a numeric IP literal without DNS lookup."""
  raw_ip, port = address
  clean_ip = raw_ip.strip().strip("[]")
  try:
    ipaddress.ip_address(clean_ip.split("%", 1)[0])
  except ValueError as exc:
    raise SsrfBlockedError(
        f"Refusing non-IP pinned connection target {raw_ip!r}."
    ) from exc
  infos = socket.getaddrinfo(
      clean_ip,
      port,
      0,
      socket.SOCK_STREAM,
      0,
      socket.AI_NUMERICHOST,
  )
  last_err: OSError | None = None
  for family, socktype, proto, _, sockaddr in infos:
    sock: socket.socket | None = None
    try:
      sock = socket.socket(family, socktype, proto)
      if timeout is not _DEFAULT_SOCKET_TIMEOUT:
        sock.settimeout(timeout)
      if source_address:
        sock.bind(source_address)
      sock.connect(sockaddr)
      return sock
    except OSError as exc:
      last_err = exc
      if sock is not None:
        sock.close()
  if last_err is not None:
    raise last_err
  raise OSError(f"Failed to connect to pinned IP {clean_ip!r}:{port}")


def _dial_pinned_ips(
    pinned_ips: Sequence[str],
    host: str,
    port: int,
    *,
    timeout: Any,
    source_address: tuple[str, int] | None,
    create_connection_fn: Callable[..., socket.socket],
) -> socket.socket:
  """Dials validated pinned IP literals directly without DNS re-resolution."""
  if not pinned_ips:
    raise SsrfBlockedError(
        f"Refusing unpinned TCP connection to {host!r}; no validated IP."
    )
  last_err: OSError | None = None
  for ip_str in pinned_ips:
    try:
      sock = create_connection_fn((ip_str, port), timeout, source_address)
    except OSError as exc:
      last_err = exc
      continue
    try:
      sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError as exc:
      if exc.errno != errno.ENOPROTOOPT:
        sock.close()
        raise
    return sock
  if last_err is not None:
    raise last_err
  raise OSError(f"Failed to connect to any pinned IP for {host!r}:{port}")


class _PinnedHTTPConnection(http.client.HTTPConnection):
  """HTTPConnection that dials pre-validated IPs while keeping `Host` intact."""

  def __init__(
      self,
      host: str,
      port: int | None = None,
      *,
      timeout: Any = _DEFAULT_SOCKET_TIMEOUT,
      source_address: tuple[str, int] | None = None,
      blocksize: int = 8192,
      pinned_ips: Sequence[str] = (),
  ) -> None:
    """Initializes a pinned HTTP connection."""
    super().__init__(
        host,
        port=port,
        timeout=timeout,
        source_address=source_address,
        blocksize=blocksize,
    )
    self._pinned_ips = tuple(pinned_ips)
    self._create_connection = _create_numeric_connection

  def connect(self) -> None:
    """Connects directly to a pre-validated IP literal without DNS lookup."""
    sys.audit("http.client.connect", self, self.host, self.port)
    self.sock = _dial_pinned_ips(
        self._pinned_ips,
        self.host,
        self.port,
        timeout=self.timeout,
        source_address=getattr(self, "source_address", None),
        create_connection_fn=self._create_connection,
    )
    if getattr(self, "_tunnel_host", None):
      tunnel_fn = getattr(self, "_tunnel", None)
      if callable(tunnel_fn):
        tunnel_fn()


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
  """HTTPSConnection that dials pinned IPs while preserving TLS SNI/verify."""

  def __init__(
      self,
      host: str,
      port: int | None = None,
      *,
      timeout: Any = _DEFAULT_SOCKET_TIMEOUT,
      source_address: tuple[str, int] | None = None,
      context: ssl.SSLContext | None = None,
      blocksize: int = 8192,
      pinned_ips: Sequence[str] = (),
  ) -> None:
    """Initializes a pinned HTTPS connection."""
    super().__init__(
        host,
        port=port,
        timeout=timeout,
        source_address=source_address,
        context=context,
        blocksize=blocksize,
    )
    self._pinned_ips = tuple(pinned_ips)
    self._create_connection = _create_numeric_connection

  def connect(self) -> None:
    """Connects to a pinned IP and wraps TLS with original `server_hostname`."""
    sys.audit("http.client.connect", self, self.host, self.port)
    raw_sock = _dial_pinned_ips(
        self._pinned_ips,
        self.host,
        self.port,
        timeout=self.timeout,
        source_address=getattr(self, "source_address", None),
        create_connection_fn=self._create_connection,
    )
    self.sock = raw_sock
    try:
      tunnel_host = getattr(self, "_tunnel_host", None)
      if tunnel_host:
        tunnel_fn = getattr(self, "_tunnel", None)
        if callable(tunnel_fn):
          tunnel_fn()
        server_hostname = str(tunnel_host)
      else:
        server_hostname = self.host
      ssl_ctx: Any = getattr(self, "_context", None)
      if ssl_ctx is None:
        ssl_ctx = ssl.create_default_context()
      self.sock = ssl_ctx.wrap_socket(raw_sock, server_hostname=server_hostname)
    except BaseException:
      raw_sock.close()
      self.sock = None
      raise


def _extract_pinned_ips(req: urllib.request.Request) -> tuple[str, ...]:
  """Extracts pre-validated pinned IPs from `req` or fails closed."""
  if isinstance(req, _PinnedRequest) and req.pinned_ips:
    return req.pinned_ips
  raise SsrfBlockedError(
      f"Refusing unpinned request to {req.full_url!r}; target IP must be"
      " pre-validated before connecting."
  )


class _PinnedHTTPHandler(urllib.request.HTTPHandler):
  """HTTPHandler that connects exclusively via `_PinnedHTTPConnection`."""

  def http_open(self, req: urllib.request.Request) -> Any:
    return self.do_open(
        _PinnedHTTPConnection,
        req,
        pinned_ips=_extract_pinned_ips(req),
    )


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
  """HTTPSHandler that connects exclusively via `_PinnedHTTPSConnection`."""

  def https_open(self, req: urllib.request.Request) -> Any:
    return self.do_open(
        _PinnedHTTPSConnection,
        req,
        context=getattr(self, "_context", None),
        pinned_ips=_extract_pinned_ips(req),
    )


def make_pinned_request(
    url: str,
    *,
    data: Any = None,
    headers: Mapping[str, str] | None = None,
    method: str | None = None,
    pinned_ips: Sequence[str] = (),
) -> urllib.request.Request:
  """Builds an IP-pinned `urllib.request.Request` for `build_pinned_opener`."""
  if isinstance(pinned_ips, (str, bytes)):
    raise SsrfBlockedError(
        "`pinned_ips` must be a sequence of IP addresses, not a bare string."
    )
  normalized_ips: list[str] = []
  for raw_ip in pinned_ips:
    clean_ip = str(raw_ip or "").strip()
    if not clean_ip:
      continue
    try:
      normalized_ips.append(str(_parse_ip_address(clean_ip)))
    except ValueError as exc:
      raise SsrfBlockedError(
          f"Refusing non-IP pinned address {clean_ip!r}."
      ) from exc
  if not normalized_ips:
    raise SsrfBlockedError(
        "Refusing unpinned request; `pinned_ips` must be non-empty."
    )
  return _PinnedRequest(
      url,
      data=data,
      headers=headers,
      method=method,
      pinned_ips=tuple(normalized_ips),
  )


def build_pinned_opener(
    *,
    ssl_context: ssl.SSLContext | None = None,
    redirect_handler: urllib.request.HTTPRedirectHandler | None = None,
) -> urllib.request.OpenerDirector:
  """Builds a minimal `OpenerDirector` dialing only pre-validated pinned IPs."""
  opener = urllib.request.OpenerDirector()
  for handler in (
      urllib.request.UnknownHandler(),
      _PinnedHTTPHandler(),
      _PinnedHTTPSHandler(context=ssl_context),
      urllib.request.HTTPDefaultErrorHandler(),
      urllib.request.HTTPErrorProcessor(),
  ):
    opener.add_handler(handler)
  if redirect_handler is not None:
    opener.add_handler(redirect_handler)
  return opener


def _close_response_quietly(fp: Any) -> None:
  """Best-effort close for redirect response streams on blocked redirects."""
  if fp is None:
    return
  try:
    fp.close()
  except (AttributeError, OSError):
    # Best-effort close on blocked redirect; fp may be a test stub or closed.
    pass


class _SsrfSafeRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Re-validates redirect hops, pins IPs, and blocks credential leakage."""

  def __init__(
      self,
      *,
      allow_private_network: bool,
      resolve_host_fn: Callable[[str, int], list[str]] | None,
      private_network_allowlist: Sequence[str] = (),
      has_credentials: bool = False,
      auth_header: str = "",
  ) -> None:
    """Initializes the SSRF-safe redirect handler."""
    super().__init__()
    self._allow_private_network = allow_private_network
    self._resolve_host_fn = resolve_host_fn
    self._private_network_allowlist = tuple(private_network_allowlist)
    self._has_credentials = has_credentials
    self._sensitive_headers = _sensitive_header_names(auth_header)

  def redirect_request(  # pylint: disable=too-many-positional-arguments
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> urllib.request.Request | None:
    old_parsed = urllib.parse.urlparse(req.full_url)
    try:
      pre_parsed = validate_target_url(
          newurl,
          allow_private_network=self._allow_private_network,
          resolve_dns=False,
          private_network_allowlist=self._private_network_allowlist,
      )
      old_origin = _url_origin(old_parsed)
      new_origin = _url_origin(pre_parsed)
      cross_origin = new_origin != old_origin
      if cross_origin and self._has_credentials:
        raise SsrfBlockedError(
            "Blocked cross-origin redirect for authenticated connector from"
            f" {old_origin[0]}://{old_origin[1]}:{old_origin[2]} to"
            f" {new_origin[0]}://{new_origin[1]}:{new_origin[2]} to prevent"
            " credential leakage."
        )
      _, new_pinned_ips = validate_and_resolve_target_url(
          newurl,
          allow_private_network=self._allow_private_network,
          resolve_dns=True,
          resolve_host_fn=self._resolve_host_fn,
          private_network_allowlist=self._private_network_allowlist,
      )
    except Exception:
      _close_response_quietly(fp)
      raise

    redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
    if redirected is None:
      return None

    if cross_origin:
      for hdr in list(redirected.headers):
        if hdr.lower() in self._sensitive_headers:
          redirected.headers.pop(hdr, None)
      for hdr in list(redirected.unredirected_hdrs):
        if hdr.lower() in self._sensitive_headers:
          redirected.unredirected_hdrs.pop(hdr, None)

    pinned_req = _PinnedRequest(
        redirected.full_url,
        data=redirected.data,
        headers=dict(redirected.headers),
        origin_req_host=redirected.origin_req_host,
        unverifiable=redirected.unverifiable,
        method=redirected.get_method(),
        pinned_ips=new_pinned_ips,
    )
    pinned_req.unredirected_hdrs = dict(redirected.unredirected_hdrs)
    return pinned_req


def _clamp_timeout(raw_timeout: Any) -> float:
  if raw_timeout is None or (isinstance(raw_timeout, str) and not raw_timeout):
    return DEFAULT_TIMEOUT_S
  try:
    val = float(raw_timeout)
  except (TypeError, ValueError) as exc:
    raise ConnectorError(f"Invalid timeout_s value: {raw_timeout!r}") from exc
  return max(MIN_TIMEOUT_S, min(MAX_TIMEOUT_S, val))


def _sanitize_headers_dict(raw_headers: Any) -> dict[str, str]:
  """Validates and normalizes a mapping of HTTP header names and values.

  Args:
    raw_headers: Optional mapping of HTTP header names to values.

  Returns:
    Dictionary of sanitized string header names and values.

  Raises:
    ConnectorError: If `raw_headers` is not a mapping or contains invalid
      header names or values with newline characters.
  """
  if not raw_headers:
    return {}
  if not isinstance(raw_headers, Mapping):
    raise ConnectorError(
        "Headers must be a JSON object mapping strings to strings."
    )
  cleaned: dict[str, str] = {}
  for k, v in raw_headers.items():
    key = str(k).strip()
    if not key or not _VALID_HEADER_NAME_RE.fullmatch(key):
      raise ConnectorError(f"Invalid header name: {k!r}")
    if key.lower() in _FORBIDDEN_REQUEST_HEADERS:
      raise ConnectorError(f"Forbidden HTTP header: {key!r}")
    val = str(v)
    if "\r" in val or "\n" in val or "\x00" in val:
      raise ConnectorError(f"Invalid header value for {key!r}")
    cleaned[key] = val
  return cleaned


class ConnectorEngine:
  """Manages connector configs in `${PLUGIN_DATA}/connectors.json`."""

  def __init__(
      self,
      *,
      data_dir: str | os.PathLike[str] | None = None,
      store: secret_store.SecretStore | None = None,
      opener: Any = None,
      resolve_host_fn: Callable[[str, int], list[str]] | None = None,
      env: Mapping[str, str] | None = None,
  ) -> None:
    """Initializes the connector engine."""
    self._store = store or secret_store.SecretStore(data_dir=data_dir, env=env)
    self._data_dir = self._store.data_dir
    self._config_path = self._data_dir / "connectors.json"
    self._private_allowlist_path = (
        self._data_dir / PRIVATE_NETWORK_ALLOWLIST_FILENAME
    )
    self._opener = opener
    self._resolve_host_fn = resolve_host_fn
    self._env = env

  @property
  def secret_store(self) -> secret_store.SecretStore:
    """Backing cross-OS secret store instance."""
    return self._store

  @property
  def config_path(self) -> pathlib.Path:
    """Path to `${PLUGIN_DATA}/connectors.json`."""
    return self._config_path

  @property
  def private_allowlist_path(self) -> pathlib.Path:
    """Path to out-of-band `${PLUGIN_DATA}/private_network_allowlist.json`."""
    return self._private_allowlist_path

  @property
  def store(self) -> secret_store.SecretStore:
    """Underlying `SecretStore` used for credentials."""
    return self._store

  def _load_private_network_allowlist(self) -> tuple[str, ...]:
    """Loads out-of-band approved private-network hosts/CIDRs."""
    return load_private_network_allowlist(
        data_dir=self._data_dir,
        env=self._env,
    )

  def _load_registry(self) -> dict[str, dict[str, Any]]:
    """Loads the persisted connector registry from disk.

    Returns:
      Mapping of connector names to configuration dictionaries.

    Raises:
      ConnectorError: If the registry file exists but cannot be parsed.
    """
    if not self._config_path.is_file():
      return {}
    try:
      data = json.loads(self._config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
      raise ConnectorError(
          f"Failed to read connector registry at {self._config_path}: {exc}"
      ) from exc
    if not isinstance(data, Mapping):
      return {}
    raw_connectors = data.get("connectors")
    if not isinstance(raw_connectors, Mapping):
      return {}
    out: dict[str, dict[str, Any]] = {}
    for name, cfg in raw_connectors.items():
      if isinstance(name, str) and isinstance(cfg, Mapping):
        out[name] = dict(cfg)
    return out

  def _save_registry(self, connectors: Mapping[str, Mapping[str, Any]]) -> None:
    """Persists sanitized connector configurations to disk.

    Args:
      connectors: Mapping of connector names to configuration dictionaries.
    """
    sanitized: dict[str, dict[str, Any]] = {}
    for name, cfg in sorted(connectors.items()):
      entry = {
          k: v
          for k, v in cfg.items()
          if k.lower() not in _FORBIDDEN_CONFIG_KEYS
      }
      sanitized[name] = entry
    payload = {
        "version": 1,
        "connectors": sanitized,
    }
    raw = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    secret_store.write_private_bytes(self._config_path, raw)

  def list_presets(self) -> dict[str, Any]:
    """Lists all built-in external-clean connector presets."""
    return {
        "status": "ok",
        "action": "list_presets",
        "count": len(CONNECTOR_PRESETS),
        "presets": [preset.to_dict() for preset in CONNECTOR_PRESETS.values()],
    }

  def _connector_secret_refs(self, cfg: Mapping[str, Any]) -> dict[str, str]:
    """Extracts normalized secret slot references from a connector config.

    Args:
      cfg: Connector configuration mapping.

    Returns:
      Mapping of secret slot names to normalized secret store keys.
    """
    refs: dict[str, str] = {}
    raw_refs = cfg.get("secret_refs")
    if isinstance(raw_refs, Mapping):
      for slot, key in raw_refs.items():
        if str(slot).strip() and str(key).strip():
          refs[str(slot).strip()] = secret_store.normalize_secret_key(str(key))
    primary_ref = str(cfg.get("secret_ref") or "").strip()
    if primary_ref:
      norm_primary = secret_store.normalize_secret_key(primary_ref)
      if "default" not in refs and norm_primary not in refs.values():
        refs["default"] = norm_primary
    return refs

  def _is_env_origin_approved(
      self,
      name: str,
      norm_ref: str,
      *,
      preset_id: str,
      target_origin: str,
      target_hostname: str,
      preset_origin: str,
      allow_private_network: bool,
  ) -> bool:
    """Returns True if an env-var secret is out-of-band approved for origin."""
    if not target_origin:
      return False
    if (
        preset_origin and name == preset_id and preset_origin == target_origin
    ) or self._store.verify_origin_binding(norm_ref, target_origin):
      return True
    preset_for_name = CONNECTOR_PRESETS.get(name)
    if (
        preset_for_name is not None
        and preset_for_name.base_url
        and not preset_for_name.supports_private_network
    ):
      return False
    return target_origin in load_connector_allowed_origins(env=self._env) or (
        allow_private_network
        and target_origin.startswith("https://")
        and is_host_in_private_allowlist(
            target_hostname, self._load_private_network_allowlist()
        )
    )

  def _public_connector_view(
      self, name: str, cfg: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Builds a redacted public summary dictionary for a connector."""
    refs = self._connector_secret_refs(cfg)
    raw_base_url = str(cfg.get("base_url") or "").strip()
    target_origin = _safe_origin(raw_base_url)
    target_hostname = ""
    if raw_base_url:
      parsed_base = urllib.parse.urlparse(raw_base_url)
      target_hostname = (parsed_base.hostname or "").strip().lower().rstrip(".")
    preset_id = str(cfg.get("preset") or "").strip().lower()
    preset = CONNECTOR_PRESETS.get(preset_id)
    preset_origin = _safe_origin(preset.base_url) if preset is not None else ""
    allow_private = bool(cfg.get("allow_private_network", False))
    secret_status: dict[str, dict[str, Any]] = {}
    for slot, ref_key in sorted(refs.items()):
      bound_origin = self._store.get_allowed_origin(ref_key) or ""
      if self._store.has_env_override(ref_key):
        try:
          origin_approved = self._is_env_origin_approved(
              name,
              ref_key,
              preset_id=preset_id,
              target_origin=target_origin,
              target_hostname=target_hostname,
              preset_origin=preset_origin,
              allow_private_network=allow_private,
          )
        except (ConnectorError, ValueError):
          origin_approved = False
      else:
        origin_approved = bool(target_origin and bound_origin == target_origin)
      secret_status[slot] = {
          "secret_ref": ref_key,
          "configured": self._store.has_secret(ref_key),
          "env_override_var": secret_store.env_var_name(ref_key),
          "allowed_origin": bound_origin,
          "origin_approved": origin_approved,
      }
    return {
        "name": name,
        "preset": cfg.get("preset", "custom_http"),
        "base_url": cfg.get("base_url", ""),
        "protocol": cfg.get("protocol", "rest"),
        "auth_type": cfg.get("auth_type", "bearer"),
        "auth_header": cfg.get("auth_header", ""),
        "auth_query_param": cfg.get("auth_query_param", ""),
        "username": cfg.get("username", ""),
        "health_path": cfg.get("health_path", ""),
        "allow_private_network": bool(cfg.get("allow_private_network", False)),
        "default_headers": secret_store.redact_secrets(
            cfg.get("default_headers") or {}
        ),
        "secret_ref": cfg.get("secret_ref", ""),
        "secret_refs": refs,
        "secrets_status": secret_status,
    }

  def list_connectors(self) -> dict[str, Any]:
    """Lists all user-configured connectors with credential readiness status."""
    connectors = self._load_registry()
    return {
        "status": "ok",
        "action": "list",
        "config_path": str(self._config_path),
        "secret_backend": self._store.backend_info(),
        "count": len(connectors),
        "connectors": [
            self._public_connector_view(name, cfg)
            for name, cfg in sorted(connectors.items())
        ],
    }

  def _check_env_alias_collision(
      self,
      name: str,
      connectors: Mapping[str, Mapping[str, Any]],
      secret_refs: Mapping[str, str],
  ) -> dict[str, Any] | None:
    """Rejects new connector names that alias another connector's env var."""

    def _err(msg: str) -> dict[str, Any]:
      return {
          "ok": False,
          "status": "error",
          "error_code": "connector_env_alias_collision",
          "action": "configure",
          "name": name,
          "error": msg,
      }

    if name[-1] in ("_", "-", ".") or re.search(r"[_.-]{2,}", name):
      return _err(
          f"Invalid connector name {name!r}: trailing or consecutive separators"
          " alias `GEMCAD_SECRET_CONNECTOR_*` environment variables."
      )
    new_token = _env_collision_token(name)
    for other_name in connectors:
      if _env_collision_token(other_name) == new_token:
        return _err(
            f"Connector name {name!r} collides with existing connector"
            f" {other_name!r} in `GEMCAD_SECRET_CONNECTOR_*` naming."
        )
    for other_preset in CONNECTOR_PRESETS:
      if (
          other_preset != name
          and _env_collision_token(other_preset) == new_token
      ):
        return _err(
            f"Connector name {name!r} collides with built-in preset"
            f" {other_preset!r} in `GEMCAD_SECRET_CONNECTOR_*` naming."
        )
    if secret_refs:
      existing_env_vars: dict[str, str] = {}
      for other_name, other_cfg in connectors.items():
        for other_ref in self._connector_secret_refs(other_cfg).values():
          existing_env_vars[secret_store.env_var_name(other_ref)] = other_name
      for ref_key in sorted(set(secret_refs.values())):
        derived_env = secret_store.env_var_name(ref_key)
        if derived_env in existing_env_vars:
          return _err(
              f"Connector {name!r} derives `{derived_env}` which collides with"
              f" existing connector {existing_env_vars[derived_env]!r}."
          )
    return None

  def configure(self, args: Mapping[str, Any]) -> dict[str, Any]:
    """Creates or updates a connector definition in `connectors.json`."""
    for forbidden in _FORBIDDEN_CONFIG_KEYS:
      if forbidden in args and args.get(forbidden) not in (None, ""):
        raw_name_hint = str(
            args.get("name") or args.get("preset") or ""
        ).strip()
        return {
            "status": "error",
            "error_code": "raw_secret_tool_arg_disabled",
            "action": "configure",
            "error": (
                f"Refusing to accept raw secret field {forbidden!r} in"
                " action='configure'. Configure non-secret metadata first,"
                " then open the local OS-keychain vault card via"
                " `gemcad_manage_secrets` (or set GEMCAD_SECRET_* env vars)"
                " so credentials never enter chat or connectors.json."
            ),
            "next_action": secret_vault_app.build_secret_vault_next_action(
                connector=raw_name_hint,
                title=(
                    f"{raw_name_hint} Credentials"
                    if raw_name_hint
                    else "Connector Credentials"
                ),
            ),
        }

    if ("secret_ref" in args and args.get("secret_ref") not in (None, "")) or (
        "secret_refs" in args and args.get("secret_refs") not in (None, {})
    ):
      return {
          "ok": False,
          "status": "error",
          "error_code": "secret_ref_override_disabled",
          "action": "configure",
          "error": (
              "Custom `secret_ref` and `secret_refs` overrides are disabled on"
              " action='configure'. Connector credentials are always derived"
              " as `connector.<name>.<slot>` and isolated from native CAD keys"
              " such as `onshape.*`."
          ),
      }

    preset_id = str(args.get("preset") or "").strip().lower()
    raw_name = str(args.get("name") or preset_id or "").strip()
    if not raw_name:
      return {
          "status": "error",
          "action": "configure",
          "error": "Provide `name` (or `preset`) to configure a connector.",
      }
    name = normalize_connector_name(raw_name)
    connectors = self._load_registry()
    existing_cfg = connectors.get(name)

    if not preset_id:
      if existing_cfg is not None and str(existing_cfg.get("preset") or ""):
        preset_id = str(existing_cfg.get("preset") or "").strip().lower()
      else:
        preset_id = name if name in CONNECTOR_PRESETS else "custom_http"
    if preset_id not in CONNECTOR_PRESETS:
      return {
          "status": "error",
          "action": "configure",
          "error": (
              f"Unknown preset {preset_id!r}. Valid presets:"
              f" {', '.join(sorted(CONNECTOR_PRESETS))}."
          ),
      }
    preset = CONNECTOR_PRESETS[preset_id]

    if existing_cfg is not None and "allow_private_network" not in args:
      allow_private = bool(existing_cfg.get("allow_private_network", False))
    else:
      allow_private = bool(args.get("allow_private_network", False))

    existing_base_url = (
        str(existing_cfg.get("base_url") or "").strip().rstrip("/")
        if existing_cfg is not None
        else ""
    )
    explicit_base_url = str(args.get("base_url") or "").strip()
    if explicit_base_url:
      base_url = explicit_base_url
    elif existing_cfg is not None:
      existing_preset = str(existing_cfg.get("preset") or "").strip().lower()
      if (
          args.get("preset")
          and preset_id != existing_preset
          and preset.base_url
      ):
        base_url = preset.base_url
      else:
        base_url = existing_base_url or preset.base_url
    else:
      base_url = preset.base_url
    base_url = base_url.strip()

    if not base_url:
      return {
          "status": "error",
          "action": "configure",
          "name": name,
          "error": (
              f"Preset {preset_id!r} requires an explicit `base_url` (for"
              " example https://windchill.example.com/Windchill/servlet/odata)."
          ),
      }
    if existing_cfg is not None and existing_base_url:
      requested_base_url = base_url.rstrip("/")
      origin_changed = False
      try:
        origin_changed = secret_store.origin_from_url(
            requested_base_url
        ) != secret_store.origin_from_url(existing_base_url)
      except ValueError:
        origin_changed = True
      if requested_base_url != existing_base_url or origin_changed:
        return {
            "ok": False,
            "status": "error",
            "error_code": "connector_base_url_immutable",
            "action": "configure",
            "name": name,
            "existing_base_url": existing_base_url,
            "requested_base_url": requested_base_url,
            "error": (
                f"Cannot change `base_url` on existing connector {name!r} from"
                f" {existing_base_url!r} to {requested_base_url!r}. Configure"
                " a new connector name, or remove the connector, delete its"
                " stored secret(s) in `gemcad_manage_secrets`, and reconfigure"
                " it for the new origin."
            ),
        }
    if allow_private:
      # Always block invalid schemes, embedded credentials, cloud metadata, and
      # link-local targets before checking the out-of-band allowlist.
      _, base_hostname, _ = _validate_permanent_url_policy(
          base_url, allow_http=True
      )
      private_allowlist = self._load_private_network_allowlist()
      if not is_host_in_private_allowlist(base_hostname, private_allowlist):
        return {
            "status": "needs_out_of_band_approval",
            "action": "configure",
            "name": name,
            "hostname": base_hostname,
            "allowlist_path": str(self._private_allowlist_path),
            "allowlist_env_var": PRIVATE_NETWORK_ALLOWLIST_ENV,
            "error": (
                f"Private-network access for host {base_hostname!r} requires"
                " out-of-band user approval (cannot be self-approved via an MCP"
                f" flag). Add {base_hostname!r} to `allowed_hosts` in"
                f" {self._private_allowlist_path} (for example"
                f' {{"allowed_hosts": ["{base_hostname}"]}}) or set'
                f" {PRIVATE_NETWORK_ALLOWLIST_ENV}={base_hostname} in your"
                " environment outside MCP, then retry configure."
            ),
        }
      validate_target_url(
          base_url,
          allow_private_network=True,
          resolve_dns=False,
          private_network_allowlist=private_allowlist,
      )
    else:
      validate_target_url(
          base_url,
          allow_private_network=False,
          resolve_dns=False,
      )

    if existing_cfg is not None:
      existing_auth_type = (
          str(existing_cfg.get("auth_type") or "none").strip().lower()
      )
      existing_auth_header = str(existing_cfg.get("auth_header") or "").strip()
      existing_auth_query_param = str(
          existing_cfg.get("auth_query_param") or ""
      ).strip()
      raw_auth_type = str(args.get("auth_type") or "").strip().lower()
      auth_type = raw_auth_type or existing_auth_type
      auth_header = (
          str(args.get("auth_header")).strip()
          if args.get("auth_header") is not None
          else existing_auth_header
      )
      auth_query_param = (
          str(args.get("auth_query_param")).strip()
          if args.get("auth_query_param") is not None
          else existing_auth_query_param
      )
      if (
          auth_type != existing_auth_type
          or auth_header != existing_auth_header
          or auth_query_param != existing_auth_query_param
      ):
        return {
            "ok": False,
            "status": "error",
            "error_code": "connector_auth_config_immutable",
            "action": "configure",
            "name": name,
            "error": (
                "Cannot change `auth_type`, `auth_header`, or"
                f" `auth_query_param` on existing connector {name!r}."
                " Configure a new connector name, or remove and recreate the"
                " connector with user-approved credentials."
            ),
        }
    else:
      auth_type = str(args.get("auth_type") or preset.auth_type).strip().lower()
      auth_header = str(args.get("auth_header") or preset.auth_header).strip()
      auth_query_param = str(
          args.get("auth_query_param") or preset.auth_query_param
      ).strip()

    if auth_type not in _ALLOWED_AUTH_TYPES:
      return {
          "status": "error",
          "action": "configure",
          "name": name,
          "error": (
              f"Unsupported auth_type {auth_type!r}; choose from"
              f" {', '.join(sorted(_ALLOWED_AUTH_TYPES))}."
          ),
      }
    _validate_auth_header_name(auth_header)
    _validate_auth_query_param(auth_query_param)
    sensitive_headers = _sensitive_header_names(auth_header)
    default_headers = dict(preset.default_headers)
    if args.get("default_headers"):
      raw_user_headers = args["default_headers"]
      if isinstance(raw_user_headers, Mapping):
        for raw_hdr_name in raw_user_headers:
          hdr_key = str(raw_hdr_name).strip()
          if hdr_key.lower() in sensitive_headers:
            return {
                "status": "error",
                "error_code": "raw_secret_tool_arg_disabled",
                "action": "configure",
                "name": name,
                "error": (
                    f"Refusing to persist sensitive header {hdr_key!r} in"
                    " `default_headers` (connectors.json). Store credentials in"
                    " the local OS keychain via `gemcad_manage_secrets` (or"
                    " GEMCAD_SECRET_* env vars) instead."
                ),
                "next_action": secret_vault_app.build_secret_vault_next_action(
                    connector=name,
                    title=f"{preset.display_name} Credentials",
                ),
            }
      user_headers = _sanitize_headers_dict(raw_user_headers)
      default_headers.update(user_headers)

    secret_refs: dict[str, str] = {}
    if auth_type != "none":
      slots = preset.required_secret_slots or ("token",)
      for slot in slots:
        ref_key = secret_store.normalize_secret_key(f"connector.{name}.{slot}")
        if not _is_connector_owned_secret_key(name, ref_key):
          raise ConnectorError(
              f"Derived secret key {ref_key!r} is outside namespace"
              f" `connector.{name}.<slot>`."
          )
        secret_refs[slot] = ref_key
      primary_ref = next(iter(secret_refs.values()))
    else:
      primary_ref = ""

    if existing_cfg is None:
      collision_err = self._check_env_alias_collision(
          name, connectors, secret_refs
      )
      if collision_err is not None:
        return collision_err

    target_origin = secret_store.origin_from_url(base_url)
    existing_refs = (
        set(self._connector_secret_refs(existing_cfg).values())
        if existing_cfg is not None
        else set()
    )
    mismatched_refs: list[tuple[str, str]] = []
    unapproved_refs: list[str] = []
    for ref_key in sorted(set(secret_refs.values())):
      if not self._store.has_stored_secret(ref_key):
        continue
      bound_origin = self._store.get_allowed_origin(ref_key)
      if bound_origin is not None and bound_origin != target_origin:
        mismatched_refs.append((ref_key, bound_origin))
      elif bound_origin is None and ref_key not in existing_refs:
        unapproved_refs.append(ref_key)

    if mismatched_refs or unapproved_refs:
      if mismatched_refs:
        first_ref, first_bound = mismatched_refs[0]
        error_code = "secret_origin_mismatch"
        is_existing_ref = (
            existing_cfg is not None and first_ref in existing_refs
        )
        blocking_keys = [k for k, _ in mismatched_refs]
        if is_existing_ref:
          hint = (
              f" Open `gemcad_manage_secrets(connector={name!r})` to rotate"
              " or delete it, or use a distinct connector name."
          )
        else:
          hint = (
              " Delete the retained secret(s) in `gemcad_manage_secrets`"
              " first, or use a distinct connector name."
          )
        msg = (
            f"Cannot configure connector {name!r} for {target_origin!r}: stored"
            f" secret {first_ref!r} is bound to {first_bound!r}.{hint}"
        )
      else:
        first_ref, first_bound = unapproved_refs[0], ""
        error_code = "secret_origin_unapproved"
        is_existing_ref = False
        blocking_keys = unapproved_refs
        msg = (
            f"Cannot attach pre-existing unbound secret {first_ref!r} to"
            f" connector {name!r} ({target_origin}). Delete it in"
            " `gemcad_manage_secrets` first, or use a distinct connector name."
        )
      if is_existing_ref:
        next_act = secret_vault_app.build_secret_vault_next_action(
            connector=name, title=f"{preset.display_name} Credentials"
        )
      else:
        next_act = secret_vault_app.build_secret_vault_next_action(
            keys=[{"key": k} for k in blocking_keys],
            title=f"{preset.display_name} Credentials",
        )
      return {
          "ok": False,
          "status": "error",
          "error_code": error_code,
          "action": "configure",
          "name": name,
          "secret_ref": first_ref,
          "target_origin": target_origin,
          "bound_origin": first_bound,
          "error": msg,
          "next_action": next_act,
      }

    entry: dict[str, Any] = {
        "preset": preset_id,
        "base_url": base_url.rstrip("/"),
        "protocol": (
            str(args.get("protocol") or preset.protocol).strip().lower()
        ),
        "auth_type": auth_type,
        "auth_header": auth_header,
        "auth_query_param": auth_query_param,
        "username": str(args.get("username") or "").strip(),
        "health_path": (
            str(
                args.get("health_path")
                if args.get("health_path") is not None
                else preset.health_path
            ).strip()
        ),
        "allow_private_network": allow_private,
        "default_headers": default_headers,
        "secret_ref": primary_ref,
        "secret_refs": secret_refs,
    }

    connectors[name] = entry
    self._save_registry(connectors)
    public_view = self._public_connector_view(name, entry)
    out: dict[str, Any] = {
        "status": "ok",
        "action": "configure",
        "config_path": str(self._config_path),
        "connector": public_view,
    }
    secrets_status = public_view.get("secrets_status") or {}
    needs_vault = auth_type != "none" and any(
        not bool(meta.get("configured"))
        or not bool(meta.get("origin_approved"))
        for meta in secrets_status.values()
    )
    if needs_vault:
      out["next_action"] = secret_vault_app.build_secret_vault_next_action(
          connector=name,
          title=f"{preset.display_name} Credentials",
          instructions=(
              f"Enter or approve credentials for connector `{name}`"
              f" ({target_origin}). Saved directly to your local OS keychain"
              " and bound to this origin."
          ),
      )
    return out

  def resolve_configured_secret_key_origin(self, key: str) -> str:
    """Returns canonical origin for `key` if configured in registry."""
    parsed = _parse_connector_secret_key(key)
    if parsed is None:
      return ""
    cfg = self._load_registry().get(parsed[0])
    return _safe_origin(cfg.get("base_url", "")) if cfg is not None else ""

  def resolve_secret_key_origin(self, key: str) -> str:
    """Resolves canonical origin for `key` from `connectors.json` or preset."""
    configured = self.resolve_configured_secret_key_origin(key)
    if configured:
      return configured
    parsed = _parse_connector_secret_key(key)
    if parsed is None:
      return ""
    preset = CONNECTOR_PRESETS.get(parsed[0])
    return _safe_origin(preset.base_url) if preset is not None else ""

  def resolve_connector_vault_keys(
      self, connector_name: str
  ) -> tuple[list[dict[str, str]], str, str]:
    """Resolves non-secret vault key descriptors for a configured connector."""
    norm_name = normalize_connector_name(connector_name)
    connectors = self._load_registry()
    cfg = connectors.get(norm_name)
    if cfg is None:
      preset = CONNECTOR_PRESETS.get(norm_name)
      if preset is None:
        raise ValueError(
            f"Connector {norm_name!r} is not configured. Configure it first"
            " via `gemcad_service_connectors(action='configure', ...)` or pass"
            " explicit `keys` to `gemcad_manage_secrets`."
        )
      slots = preset.required_secret_slots or (
          ("token",) if preset.auth_type != "none" else ()
      )
      preset_origin = (
          secret_store.origin_from_url(preset.base_url)
          if preset.base_url
          else ""
      )
      descs = [
          {
              "key": secret_store.normalize_secret_key(
                  f"connector.{norm_name}.{slot}"
              ),
              "label": (
                  f"{preset.display_name} — {slot.replace('_', ' ').title()}"
              ),
              "hint": "",
              "target_origin": preset_origin,
          }
          for slot in slots
      ]
      return (
          descs,
          f"{preset.display_name} Credentials",
          f"Saved locally for connector `{norm_name}`.",
      )

    preset_id = str(cfg.get("preset") or "custom_http")
    preset = CONNECTOR_PRESETS.get(preset_id)
    display_name = preset.display_name if preset else norm_name
    refs = self._connector_secret_refs(cfg)
    base_url = str(cfg.get("base_url") or "").strip()
    target_origin = secret_store.origin_from_url(base_url) if base_url else ""
    descs = []
    for slot, ref_key in refs.items():
      if not _is_connector_owned_secret_key(norm_name, ref_key):
        raise ValueError(
            f"Connector {norm_name!r} references disallowed secret key"
            f" {ref_key!r} outside `connector.{norm_name}.<slot>`."
        )
      descs.append({
          "key": ref_key,
          "label": f"{display_name} — {slot.replace('_', ' ').title()}",
          "hint": "",
          "target_origin": target_origin,
      })
    instr = (
        f"Credentials for connector `{norm_name}` ({base_url})."
        if base_url
        else f"Credentials for connector `{norm_name}`."
    )
    return descs, f"{display_name} Credentials", instr

  def list_all_connector_secret_refs(self) -> list[str]:
    """Returns all normalized secret key refs referenced by connectors.json."""
    refs: set[str] = set()
    for cfg in self._load_registry().values():
      if isinstance(cfg, Mapping):
        refs.update(self._connector_secret_refs(cfg).values())
    return sorted(refs)

  def _reject_raw_secret_tool_arg(
      self, args: Mapping[str, Any]
  ) -> dict[str, Any]:
    """Fails closed when a caller attempts to pass raw secret values via MCP."""
    raw_name = str(args.get("name") or "").strip()
    raw_ref = str(args.get("secret_ref") or "").strip()
    secret_slot = str(args.get("secret_name") or "").strip().lower()
    keys_hint: list[dict[str, str]] = []
    connector_hint = ""
    if raw_name:
      try:
        connector_hint = normalize_connector_name(raw_name)
      except ValueError:
        connector_hint = ""
    if raw_ref:
      try:
        norm_ref = secret_store.normalize_secret_key(raw_ref)
        keys_hint.append({"key": norm_ref, "label": norm_ref})
      except ValueError:
        pass
    elif connector_hint and secret_slot:
      try:
        norm_ref = secret_store.normalize_secret_key(
            f"connector.{connector_hint}.{secret_slot}"
        )
        keys_hint.append({"key": norm_ref, "label": norm_ref})
      except ValueError:
        pass
    env_hint = (
        secret_store.env_var_name(keys_hint[0]["key"])
        if keys_hint
        else "GEMCAD_SECRET_<KEY>"
    )
    return {
        "status": "error",
        "ok": False,
        "error_code": "raw_secret_tool_arg_disabled",
        "action": "set_secret",
        "error": (
            "Raw secret ingestion via `gemcad_service_connectors("
            "action='set_secret', secret_value=...)` is disabled so API keys"
            " and tokens never enter chat history or model context. Call"
            " `gemcad_manage_secrets` to open the inline local OS-keychain"
            f" vault card for the user, or set `{env_hint}` in headless/CLI"
            " environments."
        ),
        "env_var_alternative": env_hint,
        "next_action": secret_vault_app.build_secret_vault_next_action(
            connector=connector_hint,
            keys=keys_hint,
            title=(
                f"{connector_hint} Credentials"
                if connector_hint
                else "Local OS Keychain Vault"
            ),
        ),
    }

  def remove(self, args: Mapping[str, Any]) -> dict[str, Any]:
    """Removes a configured connector without deleting keychain secrets."""
    raw_name = str(args.get("name") or "").strip()
    if _is_truthy_delete_flag(args.get("delete_secrets", False)):
      name_hint = ""
      if raw_name:
        try:
          name_hint = normalize_connector_name(raw_name)
        except ConnectorError:
          name_hint = ""
      return {
          "ok": False,
          "status": "error",
          "error_code": "interactive_ui_required",
          "action": "remove",
          "name": name_hint,
          "error": (
              "Deleting OS-keychain secrets via `gemcad_service_connectors("
              "action='remove', delete_secrets=True)` is disabled to prevent"
              " prompt-injected credential deletion. Call `action='remove'`"
              " without `delete_secrets` to remove only the connector config,"
              " and open `gemcad_manage_secrets` so the user can click Delete"
              " interactively in the local vault card."
          ),
          "next_action": secret_vault_app.build_secret_vault_next_action(
              connector=name_hint,
              title=(
                  f"{name_hint} Credentials"
                  if name_hint
                  else "Local OS Keychain Vault"
              ),
          ),
      }
    if not raw_name:
      return {
          "status": "error",
          "action": "remove",
          "error": "Provide `name` of the connector to remove.",
      }
    name = normalize_connector_name(raw_name)
    connectors = self._load_registry()
    removed_cfg = connectors.pop(name, None)
    if removed_cfg is None:
      return {
          "status": "not_found",
          "action": "remove",
          "name": name,
          "error": f"Connector {name!r} is not configured.",
      }
    self._save_registry(connectors)

    retained_secrets = [
        ref_key
        for ref_key in sorted(
            set(self._connector_secret_refs(removed_cfg).values())
        )
        if self._store.has_stored_secret(ref_key)
    ]
    out: dict[str, Any] = {
        "status": "ok",
        "action": "remove",
        "name": name,
        "deleted_secret_refs": [],
        "retained_secret_refs": retained_secrets,
    }
    if retained_secrets:
      out["note"] = (
          "Stored OS-keychain secrets were retained. Open"
          " `gemcad_manage_secrets` if the user wants to delete them"
          " interactively."
      )
      out["next_action"] = secret_vault_app.build_secret_vault_next_action(
          keys=[{"key": k} for k in retained_secrets],
          title=f"{name} Credentials",
      )
    return out

  def _resolve_auth(
      self,
      name: str,
      cfg: Mapping[str, Any],
  ) -> tuple[dict[str, str], dict[str, str], list[str]]:
    """Builds in-memory auth headers/query params and tracks secrets."""
    auth_type = str(cfg.get("auth_type") or "none").strip().lower()
    headers: dict[str, str] = {}
    query: dict[str, str] = {}
    secrets_used: list[str] = []
    if auth_type == "none":
      return headers, query, secrets_used

    base_url = str(cfg.get("base_url") or "").strip()
    target_origin = secret_store.origin_from_url(base_url)
    target_hostname = (
        (urllib.parse.urlparse(base_url).hostname or "")
        .strip()
        .lower()
        .rstrip(".")
    )
    preset_id = str(cfg.get("preset") or "").strip().lower()
    preset = CONNECTOR_PRESETS.get(preset_id)
    preset_origin = (
        secret_store.origin_from_url(preset.base_url)
        if (preset is not None and preset.base_url)
        else ""
    )

    refs = self._connector_secret_refs(cfg)
    primary = str(cfg.get("secret_ref") or "").strip()
    all_configured_refs = list(refs.values())
    if primary:
      all_configured_refs.append(secret_store.normalize_secret_key(primary))
    for configured_ref in all_configured_refs:
      if not _is_connector_owned_secret_key(name, configured_ref):
        raise SecretOriginError(
            f"Refusing to access secret key {configured_ref!r} for connector"
            f" {name!r}: connector credentials must stay within"
            f" `connector.{name}.<slot>` and cannot access native CAD or"
            " cross-connector secrets.",
            error_code="secret_namespace_violation",
            connector_name=name,
            secret_ref=configured_ref,
            target_origin=target_origin,
        )

    def _load_verified_ref(ref: str) -> str | None:
      norm_ref = secret_store.normalize_secret_key(ref)
      if not _is_connector_owned_secret_key(name, norm_ref):
        raise SecretOriginError(
            f"Refusing to access secret key {norm_ref!r} for connector"
            f" {name!r}: connector credentials must stay within"
            f" `connector.{name}.<slot>`.",
            error_code="secret_namespace_violation",
            connector_name=name,
            secret_ref=norm_ref,
            target_origin=target_origin,
        )
      if self._store.has_env_override(norm_ref):
        env_origin_approved = self._is_env_origin_approved(
            name,
            norm_ref,
            preset_id=preset_id,
            target_origin=target_origin,
            target_hostname=target_hostname,
            preset_origin=preset_origin,
            allow_private_network=bool(cfg.get("allow_private_network", False)),
        )
        if not env_origin_approved:
          raise SecretOriginError(
              f"Refusing to send environment secret {norm_ref!r} to unapproved"
              f" origin {target_origin!r} for connector {name!r}. Approve it"
              " out-of-band via"
              f" {CONNECTOR_ALLOWED_ORIGINS_ENV}={target_origin} or"
              f" {PRIVATE_NETWORK_ALLOWLIST_FILENAME} (HTTPS private hosts), or"
              " save the secret in"
              f" `gemcad_manage_secrets(connector={name!r})`.",
              error_code="secret_origin_unapproved",
              connector_name=name,
              secret_ref=norm_ref,
              target_origin=target_origin,
              bound_origin=self._store.get_allowed_origin(norm_ref) or "",
          )
        return self._store.get_secret(norm_ref)

      if not self._store.has_stored_secret(norm_ref):
        return None
      bound_origin = self._store.get_allowed_origin(norm_ref)
      if not bound_origin:
        raise SecretOriginError(
            f"Stored keychain secret {norm_ref!r} has no user-approved origin"
            f" binding for connector {name!r} ({target_origin}). Call"
            f" `gemcad_manage_secrets(connector={name!r})` so the user can"
            f" re-save it bound to {target_origin}.",
            error_code="secret_origin_unapproved",
            connector_name=name,
            secret_ref=norm_ref,
            target_origin=target_origin,
            bound_origin="",
        )
      if bound_origin != target_origin:
        raise SecretOriginError(
            f"Stored keychain secret {norm_ref!r} is bound to"
            f" {bound_origin!r}, not connector {name!r} origin"
            f" {target_origin!r}. Open"
            f" `gemcad_manage_secrets(connector={name!r})` if the user wants"
            " to rotate and re-bind this secret.",
            error_code="secret_origin_mismatch",
            connector_name=name,
            secret_ref=norm_ref,
            target_origin=target_origin,
            bound_origin=bound_origin,
        )
      return self._store.get_secret(norm_ref)

    def _load_slot(*slots: str) -> str:
      for slot in slots:
        ref = refs.get(slot)
        if ref:
          val = _load_verified_ref(ref)
          if val:
            secrets_used.append(val)
            return val
      if primary:
        val = _load_verified_ref(primary)
        if val:
          secrets_used.append(val)
          return val
      expected_refs = [refs[s] for s in slots if refs.get(s)]
      if not expected_refs and primary:
        expected_refs = [primary]
      env_vars = [secret_store.env_var_name(r) for r in expected_refs]
      env_hint = (
          ", ".join(env_vars)
          if env_vars
          else "the corresponding GEMCAD_SECRET_*"
      )
      raise MissingSecretError(
          f"Missing secret for connector {name!r}. Call"
          f" `gemcad_manage_secrets(connector={name!r})` to open the inline"
          " local OS-keychain vault card for the user (never ask them to paste"
          f" secrets in chat), or set {env_hint} in headless/CLI environments.",
          connector_name=name,
          missing_refs=expected_refs,
      )

    if auth_type in ("bearer", "oauth2_client_credentials"):
      token = _load_slot("token", "access_token", "default")
      headers["Authorization"] = f"Bearer {token}"
    elif auth_type == "api_key_header":
      header_name = str(cfg.get("auth_header") or "X-API-Key").strip()
      api_key = _load_slot("api_key", "session_id", "token", "default")
      headers[header_name] = api_key
    elif auth_type == "api_key_query":
      param_name = str(cfg.get("auth_query_param") or "apiKey").strip()
      api_key = _load_slot("api_key", "token", "default")
      query[param_name] = api_key
    elif auth_type == "basic":
      if "access_key" in refs and "secret_key" in refs:
        user = _load_slot("access_key")
        passwd = _load_slot("secret_key")
      else:
        user = str(cfg.get("username") or "").strip()
        passwd = _load_slot("password", "token", "default")
      raw_pair = f"{user}:{passwd}"
      encoded = base64.b64encode(raw_pair.encode("utf-8")).decode("ascii")
      secrets_used.extend([raw_pair, encoded])
      headers["Authorization"] = f"Basic {encoded}"
    return headers, query, secrets_used

  def _execute_http(
      self,
      name: str,
      cfg: Mapping[str, Any],
      *,
      method: str,
      rel_path: str = "",
      query_params: Mapping[str, Any] | None = None,
      extra_headers: Mapping[str, str] | None = None,
      json_body: Any = None,
      raw_body: str | None = None,
      timeout_s: float = DEFAULT_TIMEOUT_S,
  ) -> dict[str, Any]:
    """Executes an SSRF-validated HTTP request for a configured connector.

    Args:
      name: Normalized connector name.
      cfg: Connector configuration mapping.
      method: HTTP request verb (such as GET or POST).
      rel_path: Relative endpoint path appended to the connector base URL.
      query_params: Optional extra query string parameters.
      extra_headers: Optional extra HTTP request headers.
      json_body: Optional JSON-serializable request payload.
      raw_body: Optional raw text request payload.
      timeout_s: Request timeout in seconds.

    Returns:
      Redacted response payload dictionary containing status and body/JSON.

    Raises:
      ConnectorError: If the requested HTTP method is not allowed.
    """
    eff_method = method.strip().upper() or "GET"
    if eff_method not in _ALLOWED_HTTP_METHODS:
      raise ConnectorError(f"Unsupported HTTP method {eff_method!r}.")
    allow_private = bool(cfg.get("allow_private_network", False))
    private_allowlist = (
        self._load_private_network_allowlist() if allow_private else ()
    )
    auth_type = str(cfg.get("auth_type") or "none").strip().lower()
    auth_header = str(cfg.get("auth_header") or "").strip()

    expected_origin = secret_store.origin_from_url(str(cfg["base_url"]))
    pre_auth_url = _join_connector_url(
        str(cfg["base_url"]), rel_path, query_params
    )
    try:
      if secret_store.origin_from_url(pre_auth_url) != expected_origin:
        raise SsrfBlockedError(
            "Request URL origin drifted from configured connector origin"
            f" {expected_origin!r}."
        )
    except ValueError as exc:
      raise SsrfBlockedError(f"Malformed request URL: {exc}") from exc
    validate_target_url(
        pre_auth_url,
        allow_private_network=allow_private,
        resolve_dns=False,
        private_network_allowlist=private_allowlist,
    )

    auth_headers, auth_query, secrets_used = self._resolve_auth(name, cfg)
    _, pinned_ips = validate_and_resolve_target_url(
        pre_auth_url,
        allow_private_network=allow_private,
        resolve_dns=True,
        resolve_host_fn=self._resolve_host_fn,
        private_network_allowlist=private_allowlist,
    )
    if auth_query:
      merged_query: dict[str, Any] = {}
      if query_params:
        merged_query.update(query_params)
      merged_query.update(auth_query)
      target_url = _join_connector_url(
          str(cfg["base_url"]), rel_path, merged_query
      )
    else:
      target_url = pre_auth_url
    try:
      if secret_store.origin_from_url(target_url) != expected_origin:
        raise SsrfBlockedError(
            "Authenticated request URL origin drifted from configured"
            f" connector origin {expected_origin!r}."
        )
    except ValueError as exc:
      raise SsrfBlockedError(f"Malformed request URL: {exc}") from exc

    headers: dict[str, str] = {"User-Agent": "GemCAD-ServiceClient/1.0"}
    headers.update(_sanitize_headers_dict(cfg.get("default_headers") or {}))
    auth_header_names_lower = {k.lower() for k in auth_headers}
    if extra_headers:
      clean_extra = _sanitize_headers_dict(extra_headers)
      for hdr_name in clean_extra:
        if hdr_name.lower() in auth_header_names_lower:
          raise ConnectorError(
              f"Per-request header {hdr_name!r} cannot override connector"
              " authentication header."
          )
      headers.update(clean_extra)
    for k in list(headers):
      if k.lower() in auth_header_names_lower:
        headers.pop(k, None)
    headers.update(auth_headers)

    sensitive_headers = _sensitive_header_names(auth_header)
    has_credentials = (
        auth_type != "none"
        or bool(auth_headers)
        or bool(auth_query)
        or any(k.lower() in sensitive_headers for k in headers)
    )

    data_bytes: bytes | None = None
    if json_body is not None:
      data_bytes = json.dumps(json_body).encode("utf-8")
      if not any(k.lower() == "content-type" for k in headers):
        headers["Content-Type"] = "application/json"
    elif raw_body is not None:
      data_bytes = str(raw_body).encode("utf-8")

    req = _PinnedRequest(
        target_url,
        data=data_bytes,
        headers=headers,
        method=eff_method,
        pinned_ips=pinned_ips,
    )
    opener = self._opener
    if opener is None:
      opener = urllib.request.build_opener(
          urllib.request.ProxyHandler({}),
          _PinnedHTTPHandler(),
          _PinnedHTTPSHandler(),
          _SsrfSafeRedirectHandler(
              allow_private_network=allow_private,
              resolve_host_fn=self._resolve_host_fn,
              private_network_allowlist=private_allowlist,
              has_credentials=has_credentials,
              auth_header=auth_header,
          ),
      )

    started = time.monotonic()
    try:
      with opener.open(req, timeout=timeout_s) as resp:
        status_code = int(getattr(resp, "status", 200))
        resp_headers = dict(getattr(resp, "headers", {}).items())
        raw_chunk = resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
      elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
      err_bytes = b""
      try:
        err_bytes = exc.read(MAX_RESPONSE_BYTES + 1)
      except (OSError, http.client.HTTPException):
        pass
      err_text = err_bytes[:MAX_RESPONSE_BYTES].decode(
          "utf-8", errors="replace"
      )
      return secret_store.redact_secrets(
          {
              "status": "http_error",
              "connector": name,
              "method": eff_method,
              "url": target_url,
              "http_status": int(exc.code),
              "elapsed_ms": elapsed_ms,
              "error": f"HTTP {exc.code}: {exc.reason}",
              "body": err_text,
              "truncated": len(err_bytes) > MAX_RESPONSE_BYTES,
          },
          secrets_used,
      )
    except (OSError, urllib.error.URLError, ConnectorError) as exc:
      elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
      err_status = (
          "ssrf_blocked" if isinstance(exc, SsrfBlockedError) else "error"
      )
      return secret_store.redact_secrets(
          {
              "status": err_status,
              "connector": name,
              "method": eff_method,
              "url": target_url,
              "elapsed_ms": elapsed_ms,
              "error": str(exc),
          },
          secrets_used,
      )

    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    truncated = len(raw_chunk) > MAX_RESPONSE_BYTES
    body_bytes = raw_chunk[:MAX_RESPONSE_BYTES]
    body_text = body_bytes.decode("utf-8", errors="replace")

    parsed_json: Any = None
    content_type = str(
        resp_headers.get("Content-Type")
        or resp_headers.get("content-type")
        or ""
    ).lower()
    if not truncated and (
        "json" in content_type or body_text.lstrip().startswith(("{", "["))
    ):
      try:
        parsed_json = json.loads(body_text)
      except ValueError:
        parsed_json = None

    result: dict[str, Any] = {
        "status": "ok",
        "connector": name,
        "method": eff_method,
        "url": target_url,
        "http_status": status_code,
        "elapsed_ms": elapsed_ms,
        "response_bytes": len(body_bytes),
        "truncated": truncated,
        "headers": resp_headers,
    }
    if parsed_json is not None:
      result["json"] = parsed_json
    else:
      result["body"] = body_text
    return secret_store.redact_secrets(result, secrets_used)

  def test_connection(self, args: Mapping[str, Any]) -> dict[str, Any]:
    """Tests connectivity and auth for a configured connector."""
    raw_name = str(args.get("name") or "").strip()
    if not raw_name:
      return {
          "status": "error",
          "action": "test_connection",
          "error": "Provide `name` of the connector to test.",
      }
    name = normalize_connector_name(raw_name)
    connectors = self._load_registry()
    cfg = connectors.get(name)
    if cfg is None:
      return {
          "status": "not_found",
          "action": "test_connection",
          "name": name,
          "error": f"Connector {name!r} is not configured.",
      }

    timeout_s = _clamp_timeout(args.get("timeout_s", 10.0))
    if str(cfg.get("protocol") or "rest").lower() == "graphql":
      resp = self._execute_http(
          name,
          cfg,
          method="POST",
          rel_path="",
          json_body={"query": "{ __typename }"},
          timeout_s=timeout_s,
      )
    else:
      health_path = str(
          args.get("path")
          if args.get("path") is not None
          else cfg.get("health_path") or ""
      )
      resp = self._execute_http(
          name,
          cfg,
          method="GET",
          rel_path=health_path,
          timeout_s=timeout_s,
      )
    return {
        "action": "test_connection",
        "connected": resp.get("status") == "ok",
        **resp,
    }

  def request(self, args: Mapping[str, Any]) -> dict[str, Any]:
    """Executes a REST or GraphQL request through a configured connector."""
    raw_name = str(args.get("name") or "").strip()
    if not raw_name:
      return {
          "status": "error",
          "action": "request",
          "error": "Provide `name` of the configured connector.",
      }
    name = normalize_connector_name(raw_name)
    connectors = self._load_registry()
    cfg = connectors.get(name)
    if cfg is None:
      return {
          "status": "not_found",
          "action": "request",
          "name": name,
          "error": f"Connector {name!r} is not configured.",
      }

    timeout_s = _clamp_timeout(args.get("timeout_s"))
    gql_query = args.get("graphql_query")
    if gql_query:
      gql_payload: dict[str, Any] = {"query": str(gql_query)}
      if isinstance(args.get("graphql_variables"), Mapping):
        gql_payload["variables"] = dict(args["graphql_variables"])
      method = str(args.get("method") or "POST")
      resp = self._execute_http(
          name,
          cfg,
          method=method,
          rel_path=str(args.get("path") or ""),
          query_params=(
              args.get("query_params")
              if isinstance(args.get("query_params"), Mapping)
              else None
          ),
          extra_headers=(
              _sanitize_headers_dict(args.get("headers"))
              if args.get("headers")
              else None
          ),
          json_body=gql_payload,
          timeout_s=timeout_s,
      )
    else:
      method = str(args.get("method") or "GET")
      resp = self._execute_http(
          name,
          cfg,
          method=method,
          rel_path=str(args.get("path") or ""),
          query_params=(
              args.get("query_params")
              if isinstance(args.get("query_params"), Mapping)
              else None
          ),
          extra_headers=(
              _sanitize_headers_dict(args.get("headers"))
              if args.get("headers")
              else None
          ),
          json_body=args.get("json_body"),
          raw_body=(
              str(args["body"]) if args.get("body") is not None else None
          ),
          timeout_s=timeout_s,
      )
    return {"action": "request", **resp}

  def handle(self, args: Mapping[str, Any]) -> dict[str, Any]:
    """Dispatches a `gemcad_service_connectors` MCP tool invocation."""
    action = str(args.get("action") or "list").strip().lower()
    if action == "set_secret" or args.get("secret_value") not in (None, ""):
      return self._reject_raw_secret_tool_arg(args)
    try:
      if action == "list_presets":
        return self.list_presets()
      if action == "list":
        return self.list_connectors()
      if action == "configure":
        return self.configure(args)
      if action == "test_connection":
        return self.test_connection(args)
      if action == "request":
        return self.request(args)
      if action == "remove":
        return self.remove(args)
      return {
          "status": "error",
          "action": action,
          "error": (
              f"Unsupported action {action!r}. Choose one of: list_presets,"
              " list, configure, test_connection, request, remove. To store"
              " or clear credentials, use `gemcad_manage_secrets`."
          ),
      }
    except SsrfBlockedError as exc:
      return {
          "status": "ssrf_blocked",
          "action": action,
          "error": str(exc),
      }
    except MissingSecretError as exc:
      return {
          "status": "error",
          "error_code": "missing_credentials",
          "action": action,
          "name": exc.connector_name,
          "missing_secret_refs": list(exc.missing_refs),
          "env_var_alternatives": [
              secret_store.env_var_name(r) for r in exc.missing_refs
          ],
          "error": str(exc),
          "next_action": secret_vault_app.build_secret_vault_next_action(
              connector=exc.connector_name,
              title=(
                  f"{exc.connector_name} Credentials"
                  if exc.connector_name
                  else "Connector Credentials"
              ),
          ),
      }
    except SecretOriginError as exc:
      return {
          "ok": False,
          "status": "error",
          "error_code": exc.error_code,
          "action": action,
          "name": exc.connector_name,
          "secret_ref": exc.secret_ref,
          "target_origin": exc.target_origin,
          "bound_origin": exc.bound_origin,
          "allowed_origins_env_var": CONNECTOR_ALLOWED_ORIGINS_ENV,
          "error": str(exc),
          "next_action": secret_vault_app.build_secret_vault_next_action(
              connector=exc.connector_name,
              title=(
                  f"{exc.connector_name} Credentials"
                  if exc.connector_name
                  else "Connector Credentials"
              ),
          ),
      }
    except (ConnectorError, secret_store.SecretStoreError, ValueError) as exc:
      return {
          "status": "error",
          "action": action,
          "error": str(exc),
      }


CONNECTOR_TOOL_SCHEMA: dict[str, Any] = {
    "name": "gemcad_service_connectors",
    "description": (
        "Manages and invokes user-configured external CAD, PLM, COTS"
        " supply-chain, and SCM REST/GraphQL connectors (Onshape, Autodesk APS,"
        " Arena PLM, Windchill, Teamcenter, DigiKey, Mouser, Nexar/Octopart,"
        " GitHub, GitLab, GrabCAD/custom HTTP). Stores non-secret connector"
        " metadata in ${PLUGIN_DATA}/connectors.json and resolves"
        " origin-bound credentials strictly within `connector.<name>.<slot>`"
        " from the native OS keychain (populated and origin-approved via the"
        " inline `gemcad_manage_secrets` vault card) or GEMCAD_SECRET_* env"
        " vars — never accepts raw secret values, custom secret_ref overrides,"
        " base_url changes on existing connectors, or model-callable secret"
        " deletion. Enforces HTTPS, SSRF blocking (metadata/link-local IPs"
        " always blocked; private networks require an out-of-band host"
        " allowlist in ${PLUGIN_DATA}/private_network_allowlist.json or"
        " GEMCAD_PRIVATE_NETWORK_ALLOWLIST), IP-pinned connections, 2 MiB"
        " response cap, 30s timeout cap, and automatic secret redaction."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": [
                    "list_presets",
                    "list",
                    "configure",
                    "test_connection",
                    "request",
                    "remove",
                ],
                "description": "Connector lifecycle or request action.",
            },
            "name": {
                "type": "string",
                "description": (
                    "Connector instance identifier (e.g. 'digikey',"
                    " 'my_windchill')."
                ),
            },
            "preset": {
                "type": "string",
                "enum": sorted(CONNECTOR_PRESETS.keys()),
                "description": "Curated built-in connector preset ID.",
            },
            "base_url": {
                "type": "string",
                "description": (
                    "HTTPS base URL (required for windchill, teamcenter,"
                    " grab_cad_custom, custom_http)."
                ),
            },
            "auth_type": {
                "type": "string",
                "enum": sorted(_ALLOWED_AUTH_TYPES),
                "description": "Authentication strategy for outgoing requests.",
            },
            "auth_header": {
                "type": "string",
                "description": "Header name for api_key_header auth.",
            },
            "auth_query_param": {
                "type": "string",
                "description": "Query parameter name for api_key_query auth.",
            },
            "username": {
                "type": "string",
                "description": "Non-secret username for HTTP Basic auth.",
            },
            "health_path": {
                "type": "string",
                "description": (
                    "Relative endpoint path used by test_connection."
                ),
            },
            "default_headers": {
                "type": "object",
                "description": "Non-secret default HTTP headers.",
            },
            "allow_private_network": {
                "type": "boolean",
                "description": (
                    "Allow RFC1918/loopback/*.internal on-prem hosts that are"
                    " explicitly listed out-of-band in"
                    " ${PLUGIN_DATA}/private_network_allowlist.json or"
                    " GEMCAD_PRIVATE_NETWORK_ALLOWLIST (cloud metadata and"
                    " link-local IPs remain permanently blocked)."
                ),
            },
            "method": {
                "type": "string",
                "enum": sorted(_ALLOWED_HTTP_METHODS),
                "description": "HTTP method for action='request'.",
            },
            "path": {
                "type": "string",
                "description": (
                    "Relative endpoint path appended to the connector base_url."
                ),
            },
            "query_params": {
                "type": "object",
                "description": "Query string parameters for action='request'.",
            },
            "headers": {
                "type": "object",
                "description": "Per-request extra HTTP headers.",
            },
            "json_body": {
                "description": "JSON-serializable request payload.",
            },
            "body": {
                "type": "string",
                "description": "Raw UTF-8 request body string.",
            },
            "graphql_query": {
                "type": "string",
                "description": "GraphQL query string for GraphQL connectors.",
            },
            "graphql_variables": {
                "type": "object",
                "description": "GraphQL variables object.",
            },
            "timeout_s": {
                "type": "number",
                "description": "Request timeout in seconds (capped at 30s).",
            },
        },
        "required": ["action"],
    },
}


def handle_gemcad_service_connectors(
    args: Mapping[str, Any],
    *,
    data_dir: str | os.PathLike[str] | None = None,
    opener: Any = None,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    store: secret_store.SecretStore | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
  """Handles `gemcad_service_connectors` MCP tool invocations."""
  engine = ConnectorEngine(
      data_dir=data_dir,
      store=store,
      opener=opener,
      resolve_host_fn=resolve_host_fn,
      env=env,
  )
  return engine.handle(args)


def handle_manage_secrets_tool(
    conversation_id: str,
    arguments: Mapping[str, Any],
    *,
    data_dir: str | os.PathLike[str] | None = None,
    store: secret_store.SecretStore | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
  """Handles `gemcad_manage_secrets` with connector key-slot resolution."""
  del conversation_id
  engine = ConnectorEngine(data_dir=data_dir, store=store, env=env)
  return secret_vault_app.handle_manage_secrets(
      arguments,
      store=engine.secret_store,
      resolve_connector_keys=engine.resolve_connector_vault_keys,
      list_extra_known_keys=engine.list_all_connector_secret_refs,
      resolve_key_origin=engine.resolve_secret_key_origin,
  )


def handle_vault_write_tool(
    conversation_id: str,
    arguments: Mapping[str, Any],
    *,
    data_dir: str | os.PathLike[str] | None = None,
    store: secret_store.SecretStore | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
  """Handles app-only `gemcad_vault_write` invocations from `ui://gemcad/vault`."""
  del conversation_id
  engine = ConnectorEngine(data_dir=data_dir, store=store, env=env)
  return secret_vault_app.handle_vault_write(
      arguments,
      store=engine.secret_store,
      list_extra_known_keys=engine.list_all_connector_secret_refs,
      resolve_key_origin=engine.resolve_secret_key_origin,
      resolve_configured_key_origin=engine.resolve_configured_secret_key_origin,
  )


def list_mcp_app_resources() -> list[dict[str, Any]]:
  """Returns MCP App resource descriptors provided by the secret vault."""
  return secret_vault_app.list_mcp_app_resources()


def read_mcp_app_resource(uri: str) -> dict[str, Any] | None:
  """Reads the inline secret vault MCP App resource if `uri` matches."""
  return secret_vault_app.read_mcp_app_resource(uri)


def handle_service_connectors_tool(
    conversation_id: str,
    arguments: Mapping[str, Any],
    *,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
  """Hub-compatible `(conversation_id, arguments)` wrapper."""
  del conversation_id
  return handle_gemcad_service_connectors(arguments, data_dir=data_dir)


def register_connector_tools(
    extra_tools: list[dict[str, Any]],
    extra_handlers: dict[str, Callable[..., Any]],
    *,
    data_dir: str | os.PathLike[str] | None = None,
) -> None:
  """Registers connector and secret-vault tools on `gemcad_mcp_server` tables."""
  extra_tools.append(dict(CONNECTOR_TOOL_SCHEMA))
  extra_handlers["gemcad_service_connectors"] = (
      lambda conv_id, args: handle_service_connectors_tool(
          conv_id, args, data_dir=data_dir
      )
  )
  extra_tools.append(dict(secret_vault_app.MANAGE_SECRETS_TOOL_SCHEMA))
  extra_handlers[secret_vault_app.MANAGE_SECRETS_TOOL_NAME] = (
      lambda conv_id, args: handle_manage_secrets_tool(
          conv_id, args, data_dir=data_dir
      )
  )
  extra_tools.append(dict(secret_vault_app.VAULT_WRITE_TOOL_SCHEMA))
  extra_handlers[secret_vault_app.VAULT_WRITE_TOOL_NAME] = (
      lambda conv_id, args: handle_vault_write_tool(
          conv_id, args, data_dir=data_dir
      )
  )


def register_mcp_tools(
    extra_tools: list[dict[str, Any]],
    extra_handlers: dict[str, Callable[..., Any]],
    *,
    flags_map: Mapping[str, Any] | None = None,
    hub: Any = None,
) -> None:
  """Standard optional-extension entry point for `gemcad_mcp_server`."""
  del flags_map, hub
  register_connector_tools(extra_tools, extra_handlers)
