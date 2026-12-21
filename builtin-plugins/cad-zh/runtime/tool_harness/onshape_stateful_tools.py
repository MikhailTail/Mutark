"""Stateful PTC Onshape Enterprise 14-tool REST v6/v9/v10 suite for GemCAD.

Provides a zero-external-dependency (pure Python stdlib) HMAC-SHA256 REST client
and stateful session (`OnshapeStatefulSession`) following Google's FluentCAD
reference implementation (`fluentcad_to_onshape` / `onshape_to_fluentcad`):
  1. Multi-source Enterprise credential loading (`~/.onshape_client_config.yaml`,
     `~/.onshape_credentials.json`, `~/.onshape_env`, or `ONSHAPE_*` env vars)
     with Google Enterprise hostname policy guards (rejects public
     `cad.onshape.com` by default) and per-session API call budget tracking
     (Enterprise Full seats include 10k API calls/year; $0.06/call overage).
  2. Native human-readable parametric CAD authoring: Variable Studios,
     `WELL_DEFINED` constrained sketches (`BTMSketch-151`), `importDerived`
     Master Sketches, offset `cPlane`, `extrude`, `revolve`, `fillet`,
     `chamfer`, `shell`, `mateConnector`, and FeatureScript evaluation /
     Feature Studio CRUD.
  3. Full 3D B-Rep, material, RGB appearance, mass-property, and kinematic
     assembly inspection & editing (occurrences, rigid 4x4 SVD/orthogonalized
     transforms, `FASTENED`/`REVOLUTE`/`SLIDER`/`CYLINDRICAL`/`PLANAR` mates,
     and BOMs).
  4. Multi-view shaded PNG rendering (`/shadedviews`) and bi-directional
     ISO-10303 STEP / Parasolid / STL / GLB exchange directly into GemCAD's
     neutral handoff pipeline (`calculix_gmsh_run_fea` for 3D FEA since native
     Onshape cloud FEA solve is UI-only, `blender_studio_render`, SOLIDWORKS,
     Siemens NX, PTC Creo, and KiCad/Allegro).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import concurrent.futures
import dataclasses
import datetime
from email import utils as email_utils
import errno
import hashlib
import heapq
import hmac
import http.client
import json
import math
import os
import pathlib
import random
import re
import secrets
import ssl
import stat
import string
import sys
import tempfile
import threading
import time
import types as py_types
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging  # pylint: disable=g-import-not-at-top

  logging = std_logging.getLogger("gemcad.onshape")  # type: ignore[assignment]

try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

# pylint: disable=g-import-not-at-top
try:
  import corp_overlay
except ImportError:
  try:
    import corp_overlay  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad import corp_overlay  # type: ignore[no-redef]
    except ImportError:
      corp_overlay = None  # type: ignore[assignment]

try:
  import secret_store
except ImportError:
  try:
    import secret_store  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad import secret_store  # type: ignore[no-redef]
    except ImportError:
      secret_store = None  # type: ignore[assignment]

try:
  import connector_engine
except ImportError:
  try:
    import connector_engine  # type: ignore[no-redef]
  except ImportError:
    try:
      from gemcad import connector_engine  # type: ignore[no-redef]
    except ImportError:
      connector_engine = None  # type: ignore[assignment]
# pylint: enable=g-import-not-at-top

PUBLIC_DEFAULT_BASE_URL = "https://cad.onshape.com"
_VALID_WVM_TYPES: frozenset[str] = frozenset({"w", "v", "m"})


def _normalize_wvm(wvm: str) -> str:
  """Normalizes and validates optional Onshape `wvm` (`'w'`, `'v'`, `'m'`)."""
  norm_wvm = (wvm or "").strip().lower()
  if norm_wvm and norm_wvm not in _VALID_WVM_TYPES:
    raise ValueError(
        f"Invalid wvm {wvm!r}. Expected 'w' (workspace), 'v' (version), "
        "or 'm' (microversion)."
    )
  return norm_wvm


PUBLIC_CREDENTIALS_REMEDIATION = (
    "Open the local OS-keychain vault card via "
    "gemcad_manage_secrets(title='Onshape API Keys', "
    "keys=[{'key': 'onshape.access_key', 'label': 'Onshape Access Key'}, "
    "{'key': 'onshape.secret_key', 'label': 'Onshape Secret Key'}]) "
    "(never paste API keys into chat), or set ONSHAPE_ACCESS_KEY / "
    "ONSHAPE_SECRET_KEY or save them in ~/.onshape_client_config.yaml "
    "(chmod 600) / ~/.onshape_env (generate keys at "
    "https://dev-portal.onshape.com). For orgs with API keys disabled, "
    "authenticate with OAuth2 PKCE via "
    "onshape_entitlement_audit(action='oauth_start', "
    "base_url='https://<tenant>.onshape.com') after configuring "
    "GEMCAD_ONSHAPE_OAUTH_CLIENT_ID (and optional client secret via "
    "gemcad_manage_secrets key 'onshape.oauth_client_secret' or "
    "GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET)."
)


def _onshape_vault_next_action() -> dict[str, Any]:
  """Returns an actionable next_action hint to open the Onshape vault card."""
  return {
      "tool": "gemcad_manage_secrets",
      "arguments": {
          "title": "Onshape API Credentials",
          "keys": [
              {"key": "onshape.access_key", "label": "Onshape Access Key"},
              {"key": "onshape.secret_key", "label": "Onshape Secret Key"},
          ],
          "instructions": (
              "Generate API keys at https://dev-portal.onshape.com. Saved"
              " locally in your OS keychain (never enters chat)."
          ),
      },
      "note": (
          "Call `gemcad_manage_secrets` to open the inline local OS-keychain"
          " card. Never ask the user to paste API keys in chat or pass raw"
          " secrets to `gemcad_setup`."
      ),
  }


def _resolve_plugin_data_dir() -> pathlib.Path | None:
  """Returns writable `${PLUGIN_DATA}` when configured outside `${PLUGIN_ROOT}`."""
  plugin_root_raw = os.environ.get("GEMCAD_PLUGIN_ROOT", "").strip()
  plugin_root = (
      pathlib.Path(plugin_root_raw).expanduser().resolve()
      if plugin_root_raw
      else None
  )
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw = os.environ.get(env_key, "").strip()
    if not raw:
      continue
    candidate = pathlib.Path(raw).expanduser().resolve()
    if plugin_root is not None:
      try:
        candidate.relative_to(plugin_root)
        continue
      except ValueError:
        pass
    return candidate
  return None


def _get_secret_store_value(key: str) -> str:
  """Safely reads a secret from `secret_store` if available."""
  if secret_store is None:
    return ""
  try:
    val = secret_store.get_secret(key)
    return str(val).strip() if val else ""
  except (OSError, ValueError, RuntimeError):
    return ""


def _delete_secret_store_value(key: str) -> None:
  """Safely removes a transient secret from `secret_store` if available."""
  if secret_store is None:
    return
  try:
    secret_store.delete_secret(key)
  except (OSError, ValueError, RuntimeError):
    pass


def _is_external_mode() -> bool:
  """Returns True when running in External Antigravity mode."""
  if corp_overlay is not None:
    return bool(corp_overlay.is_external_mode())
  return os.environ.get("GEMCAD_EXTERNAL_MODE", "").strip().lower() in (
      "1",
      "true",
      "yes",
      "on",
  )


def _load_corp_onshape() -> Any:
  """Dynamically loads optional_enterprise_overlay.corp_onshape when internal."""
  if corp_overlay is None or _is_external_mode():
    return None
  return corp_overlay.load_corp_module("corp_onshape")


def get_default_base_url() -> str:
  """Returns the active default Onshape base URL for external or internal mode."""
  if _is_external_mode():
    return PUBLIC_DEFAULT_BASE_URL
  corp_mod = _load_corp_onshape()
  if corp_mod is not None:
    return str(
        getattr(
            corp_mod, "DEFAULT_ENTERPRISE_BASE_URL", PUBLIC_DEFAULT_BASE_URL
        )
    )
  return PUBLIC_DEFAULT_BASE_URL


def get_credentials_remediation() -> str:
  """Returns mode-appropriate Onshape credential remediation guidance."""
  if _is_external_mode():
    return PUBLIC_CREDENTIALS_REMEDIATION
  corp_mod = _load_corp_onshape()
  if corp_mod is not None:
    return str(
        getattr(
            corp_mod,
            "CORP_CREDENTIALS_REMEDIATION",
            PUBLIC_CREDENTIALS_REMEDIATION,
        )
    )
  return PUBLIC_CREDENTIALS_REMEDIATION


_CORP_ONSHAPE_BOOT = _load_corp_onshape()
if _CORP_ONSHAPE_BOOT is not None:
  DEFAULT_BASE_URL = str(
      getattr(
          _CORP_ONSHAPE_BOOT,
          "DEFAULT_ENTERPRISE_BASE_URL",
          PUBLIC_DEFAULT_BASE_URL,
      )
  )
else:
  DEFAULT_BASE_URL = PUBLIC_DEFAULT_BASE_URL
GDM_SCRAPYARD_FOLDER_ID = (
    str(getattr(_CORP_ONSHAPE_BOOT, "GDM_SCRAPYARD_FOLDER_ID", ""))
    if _CORP_ONSHAPE_BOOT is not None
    else ""
)
ENTERPRISE_ANNUAL_API_QUOTA_PER_SEAT = 10000
ONSHAPE_LABS_MCP_URL = "https://fs-mcp.labs.onshape.app/mcp"
ONSHAPE_OAUTH_AUTHORIZE_URL = "https://oauth.onshape.com/oauth/authorize"
ONSHAPE_OAUTH_TOKEN_URL = "https://oauth.onshape.com/oauth/token"
ONSHAPE_OAUTH_DEFAULT_REDIRECT_URI = "http://127.0.0.1:8765/oauth/callback"
ONSHAPE_OAUTH_DEFAULT_SCOPE = "OAuth2Read OAuth2Write"
ONSHAPE_OAUTH_PRE_EXPIRY_SKEW_S = 60.0
ONSHAPE_OAUTH_STORAGE_VERSION = 2
_OAUTH_SECRET_HOST_RE = re.compile(r"[^a-z0-9_.-]+")
_ONSHAPE_OAUTH_PKCE_TTL_S = 900.0
_ONSHAPE_OAUTH_MAX_PENDING_STATES = 20
_ONSHAPE_OAUTH_LOCK = threading.Lock()
_CITC_PREFIXES: tuple[str, ...] = (
    "/nonexistent/workspace/",
    "/Volumes/nonexistent/workspace/",
)
ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE = "onshape_credentials_missing"
ONSHAPE_OAUTH_APP_MISSING_ERROR_CODE = "onshape_oauth_app_not_configured"
if _CORP_ONSHAPE_BOOT is not None:
  ONSHAPE_CREDENTIALS_REMEDIATION = str(
      getattr(
          _CORP_ONSHAPE_BOOT,
          "CORP_CREDENTIALS_REMEDIATION",
          PUBLIC_CREDENTIALS_REMEDIATION,
      )
  )
else:
  ONSHAPE_CREDENTIALS_REMEDIATION = PUBLIC_CREDENTIALS_REMEDIATION


def build_onshape_keyless_guidance(
    oauth_mcp_configured: bool,
) -> dict[str, Any]:
  """Returns keyless OAuth MCP guidance when HMAC API keys are absent."""
  if not oauth_mcp_configured:
    return {}
  return {
      "keyless_alternatives": [
          (
              "Use the already-configured OAuth `onshape-featurescript` MCP"
              f" ({ONSHAPE_LABS_MCP_URL}) for FeatureScript and Part Studio"
              " tasks without creating API keys."
          ),
          (
              "Configure Onshape HMAC API keys only when REST"
              " Part Studio, Assembly, or Drawing mutations/exports via GemCAD"
              " are required."
          ),
      ],
      "remediation": (
          "OAuth `onshape-featurescript` MCP is already configured and can be"
          " used for keyless FeatureScript/Part Studio workflows without API"
          " keys. If you need GemCAD REST/Assembly/Drawing mutations, "
          + get_credentials_remediation()
      ),
  }


_CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
_ONSHAPE_DOCS_MAX_LIMIT = 20
_ONSHAPE_RAW_API_LIMIT_20_PATH_RE = re.compile(
    r"(?:^|/)(?:translations(?:/|$)|documents/?$)",
    re.IGNORECASE,
)


def _clamp_raw_api_limit_if_needed(
    method: str,
    api_path: str,
    query_params: Any,
) -> tuple[str, Any, str]:
  """Clamps `limit > 20` on Onshape GET endpoints capped at 20 items."""
  if method.strip().upper() != "GET":
    return api_path, query_params, ""
  try:
    split = urllib.parse.urlsplit(api_path)
  except ValueError:
    return api_path, query_params, ""
  if not _ONSHAPE_RAW_API_LIMIT_20_PATH_RE.search(split.path):
    return api_path, query_params, ""

  clamped_from: int | None = None
  out_params = query_params
  if isinstance(query_params, Mapping) and "limit" in query_params:
    raw_limit = query_params["limit"]
    if not isinstance(raw_limit, bool):
      try:
        parsed_limit = int(raw_limit)
      except (TypeError, ValueError):
        parsed_limit = None
      if parsed_limit is not None and parsed_limit > _ONSHAPE_DOCS_MAX_LIMIT:
        clamped_from = parsed_limit
        out_params = dict(query_params)
        out_params["limit"] = _ONSHAPE_DOCS_MAX_LIMIT

  out_path = api_path
  if split.query:
    pairs = urllib.parse.parse_qsl(split.query, keep_blank_values=True)
    updated_pairs: list[tuple[str, str]] = []
    query_changed = False
    for key, val in pairs:
      if key == "limit":
        try:
          parsed_inline = int(val)
        except ValueError:
          parsed_inline = None
        if (
            parsed_inline is not None
            and parsed_inline > _ONSHAPE_DOCS_MAX_LIMIT
        ):
          if clamped_from is None:
            clamped_from = parsed_inline
          val = str(_ONSHAPE_DOCS_MAX_LIMIT)
          query_changed = True
      updated_pairs.append((key, val))
    if query_changed:
      out_path = urllib.parse.urlunsplit((
          split.scheme,
          split.netloc,
          split.path,
          urllib.parse.urlencode(updated_pairs),
          split.fragment,
      ))

  if clamped_from is None:
    return out_path, out_params, ""
  warning = (
      f"Clamped query parameter `limit` from {clamped_from} to"
      f" {_ONSHAPE_DOCS_MAX_LIMIT} (Onshape API maximum for {split.path!r});"
      " paginate with `offset` if additional items exist."
  )
  return out_path, out_params, warning


_VAR_REF_RE = re.compile(r"#([A-Za-z_][A-Za-z0-9_]*)")
_QUOTED_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"')

# Enterprise hostnames loaded dynamically via optional_enterprise_overlay when
# running internally (empty in external mode).
GOOGLE_ENTERPRISE_HOSTS: frozenset[str] = (
    frozenset(getattr(_CORP_ONSHAPE_BOOT, "GOOGLE_ENTERPRISE_HOSTS", ()))
    if _CORP_ONSHAPE_BOOT is not None
    else frozenset()
)

DEFAULT_PLANES: dict[str, str] = {
    "Top": "JDC",
    "Front": "JCC",
    "Right": "JEC",
}

_INVALID_TOKEN_PLACEHOLDERS: frozenset[str] = frozenset({
    "your_access_key",
    "your_secret_key",
    "placeholder_access_key",
    "placeholder_secret_key",
    "<access_key>",
    "<secret_key>",
    "access_key",
    "secret_key",
    "todo",
    "none",
    "null",
})

_URL_PATTERN = re.compile(
    r"^(?P<scheme>https?)://(?P<host>[^/\s@\\?#;]+)/documents/(?:d/)?"
    r"(?P<did>[a-fA-F0-9]{24})"
    r"(?:/(?P<wvm>[wvmWVM])/(?P<wvmid>[a-fA-F0-9]{24}))?"
    r"(?:/e/(?P<eid>[a-fA-F0-9]{24}))?",
    re.IGNORECASE,
)

_ALLOW_LOOPBACK_FOR_TESTING: bool = False  # Test-only; never set via MCP/env.
_LOOPBACK_ALLOWLIST: tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ALLOWED_DOWNLOAD_REDIRECT_SUFFIXES: tuple[str, ...] = (
    ".amazonaws.com",
    ".cloudfront.net",
)
_BINARY_DOWNLOAD_PATH_RE = re.compile(
    r"^/api/(?:v\d+/)?(?:.+/(?:externaldata|blobelements|thumbnails)(?:/|$)"
    r"|(?:externaldata|blobelements|thumbnails)(?:/|$)"
    r"|.+/(?:stl|parasolid|gltf|step)/?$)",
    re.IGNORECASE,
)
_PERCENT_TRAVERSAL_RE = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)
_URL_QUERY_RE = re.compile(r"(https?://[^\s'\"<>?]+)\?[^\s'\"<>]+")

_NEGATIVE_VAR_RE = re.compile(r"^\s*-\s*#[a-zA-Z_]")
_BARE_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
_HEX_RGB_RE = re.compile(r"^#(?:[0-9a-fA-F]{6}|[0-9a-fA-F]{3})$")
_TRANSLATION_POLL_BACKOFF_S: tuple[float, ...] = (1.0, 1.5, 2.25, 3.5, 5.0)
_NON_BLIND_EXTRUDE_BOUNDS: frozenset[str] = frozenset({
    "THROUGH_ALL",
    "UP_TO_NEXT",
    "UP_TO_FACE",
    "UP_TO_BODY",
    "UP_TO_VERTEX",
    "PART_THROUGH_ALL",
})


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  """Resolves Antigravity function_call_timeout_seconds from env or default."""
  raw = os.environ.get("GEMCAD_FUNCTION_CALL_TIMEOUT_SECONDS", "").strip()
  if raw:
    try:
      val = int(float(raw))
      if val > 0:
        return val
    except ValueError:
      pass
  return default


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = _resolve_function_call_timeout_seconds()


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
  """Disables automatic redirects so 301/302/307 responses can be re-signed."""

  def redirect_request(
      self,
      req: urllib.request.Request,
      fp: Any,
      code: int,
      msg: str,
      headers: Any,
      newurl: str,
  ) -> urllib.request.Request | None:
    del req, fp, code, msg, headers, newurl
    return None


def _is_loopback_host(hostname: str) -> bool:
  raw = (hostname or "").strip().lower()
  if raw.startswith("[") and "]" in raw:
    raw = raw[1 : raw.index("]")]
  elif raw.count(":") == 1:
    raw = raw.split(":", 1)[0]
  return raw in _LOOPBACK_ALLOWLIST


def _is_valid_dns_hostname(hostname: str) -> bool:
  """Returns True for strict ASCII DNS names without trailing or empty labels."""
  return bool(
      hostname
      and len(hostname) <= 253
      and hostname.isascii()
      and not hostname.startswith(".")
      and not hostname.endswith(".")
      and all(_DNS_LABEL_RE.match(lbl) for lbl in hostname.lower().split("."))
  )


def _is_allowed_onshape_hostname(hostname: str) -> bool:
  """Returns True strictly for `onshape.com` or valid `<labels>.onshape.com`."""
  if not _is_valid_dns_hostname(hostname):
    return False
  low = hostname.lower()
  return low == "onshape.com" or low.endswith(".onshape.com")


def _has_control_chars(text: str) -> bool:
  """Returns True if `text` contains any C0, DEL, or C1 control character."""
  return any(
      ord(ch) < 0x20 or ord(ch) == 0x7F or 0x80 <= ord(ch) <= 0x9F
      for ch in text
  )


def _is_safe_binary_download_path(clean_path: str) -> bool:
  """Returns True only for canonical Onshape API binary download paths."""
  try:
    raw_url_path = urllib.parse.urlsplit(clean_path).path
  except ValueError:
    return False
  if (
      not raw_url_path
      or "\\" in raw_url_path
      or _PERCENT_TRAVERSAL_RE.search(raw_url_path)
  ):
    return False
  decoded = raw_url_path
  for _ in range(3):
    next_decoded = urllib.parse.unquote(decoded)
    if next_decoded == decoded:
      break
    decoded = next_decoded
  if "\\" in decoded:
    return False
  for candidate in (raw_url_path, decoded):
    for seg in candidate.split("/"):
      if seg in (".", "..") or seg.split(";", 1)[0] in (".", ".."):
        return False
  return bool(
      _BINARY_DOWNLOAD_PATH_RE.match(raw_url_path)
      and _BINARY_DOWNLOAD_PATH_RE.match(decoded)
  )


def _strip_url_query(url: str) -> str:
  """Strips userinfo, query strings, and fragments for safe error messages."""
  raw = str(url or "").strip()
  if not raw:
    return ""
  try:
    p = urllib.parse.urlsplit(raw)
    if p.scheme and p.netloc:
      return urllib.parse.urlunsplit(
          (p.scheme, p.netloc.rsplit("@", 1)[-1], p.path, "", "")
      )
  except ValueError:
    pass
  no_q = raw.split("?", 1)[0].split("#", 1)[0]
  if "://" in no_q:
    scheme_part, rest = no_q.split("://", 1)
    host_part, sep, path_part = rest.partition("/")
    return f"{scheme_part}://{host_part.rsplit('@', 1)[-1]}{sep}{path_part}"
  return no_q


def _redact_payload(payload: Any, secrets_to_redact: Sequence[str] = ()) -> Any:
  """Redacts active Onshape credentials and sensitive headers via secret_store."""
  if secret_store is not None:
    return secret_store.redact_secrets(
        payload, secrets_to_redact, redact_sensitive_headers=True
    )
  if isinstance(payload, str):
    out = payload
    for tok in secrets_to_redact:
      if tok and tok in out:
        out = out.replace(tok, "[REDACTED]")
    return out
  return payload


def _redact_bytes(data: bytes, secrets_to_redact: Sequence[str] = ()) -> bytes:
  """Redacts secret tokens from raw byte buffers via `secret_store`."""
  if not data or not secrets_to_redact:
    return data
  text = data.decode("utf-8", errors="surrogateescape")
  return str(_redact_payload(text, secrets_to_redact)).encode(
      "utf-8", errors="surrogateescape"
  )


def _scrub_error_text(text: str, secrets_to_redact: Sequence[str] = ()) -> str:
  """Strips embedded URL query strings and redacts secrets from error text."""
  return str(
      _redact_payload(
          _URL_QUERY_RE.sub(r"\1", str(text or "")), secrets_to_redact
      )
  )


def _parse_and_validate_url_authority(
    url_or_base: str, *, require_base_only: bool = False
) -> tuple[str, str, int | None]:
  """Validates URL syntax, rejecting userinfo, control chars, and bad hosts."""
  raw_in = str(url_or_base or "")
  raw = raw_in.strip()
  if (
      _has_control_chars(raw_in)
      or not raw
      or any(ch.isspace() for ch in raw)
      or "\\" in raw
  ):
    raise OnshapeApiError(
        f"Invalid Onshape URL: {_strip_url_query(raw)!r}.",
        error_code="onshape_invalid_url",
    )
  try:
    parsed = urllib.parse.urlparse(raw)
    port = parsed.port
  except ValueError as exc:
    raise OnshapeApiError(
        f"Invalid Onshape URL syntax in {_strip_url_query(raw)!r}.",
        error_code="onshape_invalid_url",
    ) from exc
  if (
      not parsed.netloc
      or not parsed.netloc.isascii()
      or parsed.username is not None
      or parsed.password is not None
      or "@" in parsed.netloc
  ):
    raise OnshapeApiError(
        "Invalid Onshape URL: malformed netloc or embedded credentials"
        f" ({_strip_url_query(raw)!r}).",
        error_code="onshape_invalid_url",
    )
  host = (parsed.hostname or "").strip().lower()
  if not host or host.endswith("."):
    raise OnshapeApiError(
        f"Invalid Onshape base URL: {_strip_url_query(raw)!r}",
        error_code="onshape_invalid_url",
    )
  if require_base_only and (
      parsed.path not in ("", "/") or any(ch in raw for ch in ("?", "#", ";"))
  ):
    raise OnshapeApiError(
        "Invalid Onshape base URL: must not contain path, query, fragment, or"
        f" parameters ({_strip_url_query(raw)!r}).",
        error_code="onshape_invalid_url",
    )
  return parsed.scheme.lower(), host, port


def is_google_enterprise_host(hostname: str) -> bool:
  """Returns True if `hostname` is an authorized enterprise host internally."""
  if _is_external_mode():
    return False
  host = hostname.strip().lower()
  if host.startswith("[") and "]" in host:
    host = host[1 : host.index("]")]
  elif host.count(":") == 1:
    host = host.split(":", 1)[0]
  if _ALLOW_LOOPBACK_FOR_TESTING and _is_loopback_host(host):
    return True
  corp_mod = _load_corp_onshape()
  if corp_mod is not None and hasattr(corp_mod, "is_google_enterprise_host"):
    return bool(corp_mod.is_google_enterprise_host(host))
  return host in GOOGLE_ENTERPRISE_HOSTS


def parse_onshape_url(url: str) -> dict[str, str]:
  """Parses an Onshape document URL into host, base_url, did, wvm, wvmid, eid."""
  raw_in = str(url or "")
  if _has_control_chars(raw_in):
    raise ValueError("Invalid Onshape URL: control characters are forbidden.")
  clean_url = raw_in.strip()
  match = _URL_PATTERN.match(clean_url)
  if not match:
    raise ValueError(
        f"Invalid Onshape URL {_strip_url_query(clean_url)!r}. Expected "
        "https://<tenant>.onshape.com/documents/<did>/w/<wid>/e/<eid>"
    )
  scheme = match.group("scheme").lower()
  host = match.group("host")
  base_url = f"{scheme}://{host}"
  try:
    parsed = urllib.parse.urlparse(base_url)
  except ValueError as exc:
    raise ValueError(
        f"Invalid Onshape URL {_strip_url_query(clean_url)!r}."
    ) from exc
  if parsed.netloc != host or not parsed.netloc.isascii():
    raise ValueError(f"Invalid Onshape URL {_strip_url_query(clean_url)!r}.")
  return {
      "host": host,
      "base_url": base_url,
      "did": match.group("did").lower(),
      "wvm": (match.group("wvm") or "w").lower(),
      "wvmid": (match.group("wvmid") or "").lower(),
      "eid": (match.group("eid") or "").lower(),
  }


def validate_api_tokens(
    access_key: str | None, secret_key: str | None
) -> tuple[str, str]:
  """Validates and normalizes Onshape API access and secret tokens."""
  ak = (access_key or "").strip()
  sk = (secret_key or "").strip()
  if not ak or not sk:
    raise ValueError(
        "Missing Onshape API credentials ('access_key' / 'secret_key')."
    )
  if (
      ak.lower() in _INVALID_TOKEN_PLACEHOLDERS
      or sk.lower() in _INVALID_TOKEN_PLACEHOLDERS
  ):
    raise ValueError(
        "Invalid Onshape API credentials: placeholder token value detected."
    )
  if any(ch.isspace() for ch in ak) or any(ch.isspace() for ch in sk):
    raise ValueError(
        "Invalid Onshape API credentials: tokens must not contain whitespace."
    )
  return ak, sk


def _load_yaml_config(yaml_path: str) -> dict[str, str]:
  """Parses ~/.onshape_client_config.yaml without requiring PyYAML."""
  with open(yaml_path, "r", encoding="utf-8") as handle:
    text = handle.read()
  result: dict[str, str] = {}
  m_stack = re.search(r"default_stack:\s*(\S+)", text)
  if m_stack:
    stack = m_stack.group(1).strip().strip('"').strip("'")
    block = re.search(
        rf"^{re.escape(stack)}:\s*\n((?:\s+.+\n?)+)", text, re.MULTILINE
    )
    if block:
      for line in block.group(1).strip().splitlines():
        key, _, value = line.strip().partition(":")
        value = value.strip().strip('"').strip("'")
        if key and value:
          result[key] = value
  for key in ("access_key", "secret_key", "base_url"):
    if key not in result:
      m_key = re.search(rf"^{key}:\s*(.+)", text, re.MULTILINE)
      if m_key:
        result[key] = m_key.group(1).strip().strip('"').strip("'")
  return result


def _load_env_file(env_path: str) -> dict[str, str]:
  """Parses KEY=VALUE pairs from ~/.onshape_env (matching onshape2mjcf)."""
  result: dict[str, str] = {}
  with open(env_path, "r", encoding="utf-8") as handle:
    for raw_line in handle:
      line = raw_line.strip()
      if not line or line.startswith("#") or "=" not in line:
        continue
      if line.startswith("export "):
        line = line[len("export ") :].strip()
      key, _, value = line.partition("=")
      key = key.strip()
      value = value.strip().strip('"').strip("'")
      if key in ("ONSHAPE_ACCESS_KEY", "ONSHAPE_API_ACCESS_KEY"):
        result["access_key"] = value
      elif key in ("ONSHAPE_SECRET_KEY", "ONSHAPE_API_SECRET_KEY"):
        result["secret_key"] = value
      elif key == "ONSHAPE_BASE_URL":
        result["base_url"] = value
  return result


def _load_json_creds(json_path: str) -> dict[str, str]:
  """Loads credentials from ~/.onshape_credentials.json."""
  with open(json_path, "r", encoding="utf-8") as handle:
    data = json.load(handle)
  if not isinstance(data, dict):
    raise ValueError(f"Expected JSON object in {json_path}")
  return {str(k): str(v) for k, v in data.items() if v is not None}


def _validate_non_citc_path(
    path_obj: pathlib.Path, *, label: str
) -> pathlib.Path:
  """Rejects paths inside world-readable CitC directories."""
  expanded = os.path.abspath(os.path.expanduser(str(path_obj)))
  resolved = os.path.realpath(expanded)
  for candidate in (expanded, resolved):
    for prefix in _CITC_PREFIXES:
      if candidate.startswith(prefix):
        raise ValueError(
            f"Refusing to store {label} inside world-readable CitC path:"
            f" {path_obj}"
        )
  return pathlib.Path(expanded)


def _normalize_oauth_host_key(base_url_or_host: str) -> str:
  """Normalizes an Onshape base URL or hostname into a per-host store key."""
  raw = (base_url_or_host or "").strip()
  if not raw:
    return ""
  parsed = urllib.parse.urlparse(raw if "://" in raw else f"https://{raw}")
  hostname = (parsed.hostname or "").strip().lower()
  if not hostname:
    return ""
  port = parsed.port
  if port and not (
      (parsed.scheme == "https" and port == 443)
      or (parsed.scheme == "http" and port == 80)
  ):
    return f"{hostname}:{port}"
  return hostname


def _require_connector_engine() -> Any:
  """Returns `connector_engine` or fails closed if SSRF pinning is missing."""
  if connector_engine is None:
    raise OnshapeApiError(
        "SSRF/IP-pinning module `connector_engine` is unavailable; refusing"
        " outbound Onshape request.",
        error_code="onshape_ssrf_module_unavailable",
    )
  return connector_engine


def _check_onshape_host_policy(
    url_or_base: str,
    *,
    allow_public_onshape: bool = False,
    allow_loopback: bool = False,
    require_base_only: bool = False,
    allow_download_hosts: bool = False,
) -> bool:
  """Enforces `https://*.onshape.com` (+ optional CDN download redirect) policy."""
  scheme, host, port = _parse_and_validate_url_authority(
      url_or_base, require_base_only=require_base_only
  )
  if (
      (allow_loopback or _ALLOW_LOOPBACK_FOR_TESTING)
      and _is_loopback_host(host)
      and scheme in ("http", "https")
  ):
    return True
  err_code = (
      "onshape_redirect_blocked"
      if allow_download_hosts
      else "onshape_host_policy_blocked"
  )
  if scheme != "https" or port not in (None, 443):
    raise OnshapeApiError(
        f"Blocked Onshape URL ({scheme!r}, port={port}): only https:// on"
        " port 443 is permitted.",
        error_code=err_code,
    )
  if _is_allowed_onshape_hostname(host):
    corp_mod = _load_corp_onshape()
    if corp_mod is not None and hasattr(corp_mod, "check_corp_host_policy"):
      if policy_err := corp_mod.check_corp_host_policy(
          url_or_base, allow_public_onshape=allow_public_onshape
      ):
        raise OnshapeApiError(policy_err)
    return True
  if (
      allow_download_hosts
      and _is_valid_dns_hostname(host)
      and any(
          host.endswith(sfx) and len(host) > len(sfx)
          for sfx in _ALLOWED_DOWNLOAD_REDIRECT_SUFFIXES
      )
  ):
    return False
  raise OnshapeApiError(
      f"Blocked disallowed Onshape host {host!r}: requests must target"
      " https://onshape.com or https://<tenant>.onshape.com.",
      error_code=err_code,
  )


def _validate_and_pin_url(
    url: str,
    *,
    allow_loopback: bool = False,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    secrets_to_redact: Sequence[str] = (),
) -> tuple[str, ...]:
  """Validates SSRF/DNS policy via `connector_engine` and returns pinned IPs."""
  ce = _require_connector_engine()
  _, host, _ = _parse_and_validate_url_authority(url)
  eff_loopback = bool(
      (allow_loopback or _ALLOW_LOOPBACK_FOR_TESTING)
      and _is_loopback_host(host)
  )
  try:
    _, pinned_ips = ce.validate_and_resolve_target_url(
        url,
        allow_private_network=eff_loopback,
        resolve_dns=True,
        resolve_host_fn=resolve_host_fn,
        private_network_allowlist=_LOOPBACK_ALLOWLIST if eff_loopback else (),
    )
  except ce.ConnectorError as exc:
    raise OnshapeApiError(
        f"Blocked Onshape request to {_strip_url_query(url)!r}:"
        f" {_scrub_error_text(str(exc), secrets_to_redact)}",
        error_code="onshape_ssrf_blocked",
    ) from exc
  if not pinned_ips:
    raise OnshapeApiError(
        f"Failed to resolve validated IPs for {_strip_url_query(url)!r}.",
        error_code="onshape_ssrf_blocked",
    )
  return pinned_ips


def resolve_onshape_oauth_path(
    explicit_path: str = "", *, for_read: bool = False
) -> pathlib.Path:
  """Resolves the per-host OAuth2 token store path (never inside CitC)."""
  raw = (
      explicit_path or os.environ.get("GEMCAD_ONSHAPE_OAUTH_PATH", "")
  ).strip()
  if raw:
    target = pathlib.Path(raw)
  else:
    legacy = pathlib.Path.home() / ".config" / "gemcad" / "onshape_oauth.json"
    data_dir = _resolve_plugin_data_dir()
    if data_dir is not None:
      primary = data_dir / "onshape_oauth.json"
      if for_read and not primary.is_file() and legacy.is_file():
        target = legacy
      else:
        target = primary
    else:
      target = legacy
  return _validate_non_citc_path(target, label="Onshape OAuth2 tokens")


def resolve_onshape_oauth_app_path(
    explicit_path: str = "", *, for_read: bool = False
) -> pathlib.Path:
  """Resolves the Onshape OAuth2 app configuration file path."""
  raw = (
      explicit_path or os.environ.get("GEMCAD_ONSHAPE_OAUTH_APP_PATH", "")
  ).strip()
  if raw:
    return pathlib.Path(os.path.abspath(os.path.expanduser(raw)))
  legacy = pathlib.Path.home() / ".config" / "gemcad" / "onshape_oauth_app.json"
  data_dir = _resolve_plugin_data_dir()
  if data_dir is not None:
    primary = data_dir / "onshape_oauth_app.json"
    if for_read and not primary.is_file() and legacy.is_file():
      return legacy
    return primary
  return legacy


def load_onshape_oauth_app_config(
    *,
    client_id: str = "",
    client_secret: str = "",
    redirect_uri: str = "",
    authorize_url: str = "",
    token_url: str = "",
    scope: str = "",
    app_config_path: str = "",
) -> dict[str, str]:
  """Loads Onshape OAuth2 app config from args, env vars, keychain, and JSON."""
  file_data: dict[str, str] = {}
  cfg_path = resolve_onshape_oauth_app_path(app_config_path, for_read=True)
  source = ""
  if cfg_path.is_file():
    try:
      parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
      if isinstance(parsed, Mapping):
        for key, value in parsed.items():
          if value is not None:
            file_data[str(key)] = str(value).strip()
        source = f"oauth_app_file:{cfg_path.name}"
    except (OSError, ValueError):
      pass

  env_client_id = os.environ.get("GEMCAD_ONSHAPE_OAUTH_CLIENT_ID", "").strip()
  env_client_secret = os.environ.get(
      "GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET", ""
  ).strip()
  env_redirect_uri = os.environ.get(
      "GEMCAD_ONSHAPE_OAUTH_REDIRECT_URI", ""
  ).strip()
  env_authorize_url = os.environ.get(
      "GEMCAD_ONSHAPE_OAUTH_AUTHORIZE_URL", ""
  ).strip()
  env_token_url = os.environ.get("GEMCAD_ONSHAPE_OAUTH_TOKEN_URL", "").strip()
  env_scope = os.environ.get("GEMCAD_ONSHAPE_OAUTH_SCOPE", "").strip()

  resolved_client_id = (
      client_id.strip() or env_client_id or file_data.get("client_id", "")
  )
  resolved_client_secret = (
      client_secret.strip()
      or env_client_secret
      or _get_secret_store_value("onshape.oauth_client_secret")
      or file_data.get("client_secret", "")
  )
  resolved_redirect_uri = (
      redirect_uri.strip()
      or env_redirect_uri
      or file_data.get("redirect_uri", "")
      or ONSHAPE_OAUTH_DEFAULT_REDIRECT_URI
  )
  resolved_authorize_url = (
      authorize_url.strip()
      or env_authorize_url
      or file_data.get("authorize_url", "")
  )
  resolved_token_url = (
      token_url.strip() or env_token_url or file_data.get("token_url", "")
  )
  resolved_scope = (
      scope.strip()
      or env_scope
      or file_data.get("scope", "")
      or ONSHAPE_OAUTH_DEFAULT_SCOPE
  )
  if client_id.strip():
    source = "explicit_args"
  elif env_client_id:
    source = "environment"

  return {
      "client_id": resolved_client_id,
      "client_secret": resolved_client_secret,
      "redirect_uri": resolved_redirect_uri,
      "authorize_url": resolved_authorize_url,
      "token_url": resolved_token_url,
      "scope": resolved_scope,
      "source": source or "unconfigured",
      "app_config_path": str(cfg_path),
  }


def _resolve_oauth_endpoints(
    base_url: str,
    app_cfg: Mapping[str, str],
    *,
    allow_loopback: bool = False,
) -> tuple[str, str]:
  """Resolves Onshape OAuth2 authorize and token endpoint URLs."""
  clean_base = (base_url or get_default_base_url()).strip().rstrip("/")
  parsed = urllib.parse.urlparse(clean_base)
  is_loopback = bool(
      (allow_loopback or _ALLOW_LOOPBACK_FOR_TESTING)
      and _is_loopback_host(parsed.hostname or "")
  )
  default_auth = (
      f"{clean_base}/oauth/authorize"
      if is_loopback
      else ONSHAPE_OAUTH_AUTHORIZE_URL
  )
  default_token = (
      f"{clean_base}/oauth/token" if is_loopback else ONSHAPE_OAUTH_TOKEN_URL
  )
  return (
      str(app_cfg.get("authorize_url") or "").strip() or default_auth,
      str(app_cfg.get("token_url") or "").strip() or default_token,
  )


def _prune_pending_pkce(
    pending_map: Mapping[str, Any], *, now: float | None = None
) -> dict[str, dict[str, Any]]:
  """Removes expired PKCE entries and bounds total stored states."""
  current_time = time.time() if now is None else float(now)
  fresh: list[tuple[float, str, dict[str, Any]]] = []
  for state_key, record in pending_map.items():
    if not isinstance(record, Mapping):
      continue
    try:
      created_at = float(record.get("created_at") or 0.0)
    except (TypeError, ValueError):
      created_at = 0.0
    if (current_time - created_at) > _ONSHAPE_OAUTH_PKCE_TTL_S:
      continue
    fresh.append((created_at, str(state_key), dict(record)))
  fresh.sort(key=lambda item: item[0], reverse=True)
  kept = fresh[:_ONSHAPE_OAUTH_MAX_PENDING_STATES]
  return {state_key: record for _, state_key, record in kept}


def _oauth_secret_key(host_key: str, token_kind: str) -> str:
  """Returns the normalized SecretStore key for a per-host OAuth2 token."""
  clean_host = _OAUTH_SECRET_HOST_RE.sub(
      "_", (host_key or "").strip().lower()
  ).strip("._-")
  if not clean_host or ".." in clean_host:
    clean_host = hashlib.sha256((host_key or "").encode("utf-8")).hexdigest()[
        :24
    ]
  if len(clean_host) > 80:
    digest = hashlib.sha256(clean_host.encode("utf-8")).hexdigest()[:12]
    clean_host = f"{clean_host[:67]}_{digest}"
  return f"onshape.oauth.{clean_host}.{token_kind}"


def _resolve_oauth_secret_store(
    store_path: pathlib.Path, *, explicit_oauth_path: str = ""
) -> Any:
  """Returns a `SecretStore` scoped to the active OAuth token store."""
  if secret_store is None:
    raise RuntimeError(
        "GemCAD SecretStore is unavailable; refusing to persist plaintext"
        " Onshape OAuth2 tokens."
    )
  raw_explicit = (
      explicit_oauth_path or os.environ.get("GEMCAD_ONSHAPE_OAUTH_PATH", "")
  ).strip()
  if raw_explicit:
    data_dir: pathlib.Path | None = store_path.parent
  else:
    data_dir = _resolve_plugin_data_dir()
  return secret_store.SecretStore(data_dir=data_dir)


def _load_oauth_token_from_secret_store(
    store_obj: Any, secret_key: str, expected_base_url: str
) -> str:
  """Reads an origin-bound OAuth2 token from `SecretStore` (fails closed)."""
  clean_key = str(secret_key or "").strip()
  clean_expected = str(expected_base_url or "").strip()
  if not clean_key or not clean_expected:
    return ""
  try:
    if not store_obj.verify_origin_binding(clean_key, clean_expected):
      return ""
    val = store_obj.get_secret(clean_key)
    return str(val).strip() if val else ""
  except (OSError, ValueError, RuntimeError):
    return ""


def _read_oauth_store(path_obj: pathlib.Path) -> dict[str, Any]:
  """Reads and normalizes the per-host OAuth2 JSON store."""
  empty: dict[str, Any] = {
      "storage_version": ONSHAPE_OAUTH_STORAGE_VERSION,
      "hosts": {},
      "pending_pkce": {},
      "default_host": "",
  }
  if not path_obj.is_file():
    return empty
  try:
    raw_obj = json.loads(path_obj.read_text(encoding="utf-8"))
  except (OSError, ValueError):
    return empty
  if not isinstance(raw_obj, Mapping):
    return empty
  raw_hosts = raw_obj.get("hosts")
  hosts: dict[str, dict[str, Any]] = {}
  if isinstance(raw_hosts, Mapping):
    for host_key, entry in raw_hosts.items():
      if isinstance(entry, Mapping):
        hosts[str(host_key).strip().lower()] = dict(entry)
  raw_pending = raw_obj.get("pending_pkce")
  pending_pkce = (
      _prune_pending_pkce(raw_pending)
      if isinstance(raw_pending, Mapping)
      else {}
  )
  default_host = str(raw_obj.get("default_host") or "").strip().lower()
  try:
    storage_version = int(raw_obj.get("storage_version") or 1)
  except (TypeError, ValueError):
    storage_version = 1
  return {
      "storage_version": storage_version,
      "hosts": hosts,
      "pending_pkce": pending_pkce,
      "default_host": default_host,
  }


def _needs_oauth_store_v2_migration(store: Mapping[str, Any]) -> bool:
  """Returns True if any host entry still holds plaintext tokens or v1 schema."""
  if int(store.get("storage_version") or 1) < ONSHAPE_OAUTH_STORAGE_VERSION:
    return True
  hosts = store.get("hosts")
  if isinstance(hosts, Mapping):
    for entry in hosts.values():
      if not isinstance(entry, Mapping):
        continue
      if (
          "access_token" in entry
          or "refresh_token" in entry
          or int(entry.get("storage_version") or 1)
          < ONSHAPE_OAUTH_STORAGE_VERSION
      ):
        return True
  return False


def _migrate_v1_oauth_store_locked(
    store: dict[str, Any],
    store_path: pathlib.Path,
    *,
    explicit_oauth_path: str = "",
    rewrite_paths: Sequence[pathlib.Path] = (),
) -> tuple[dict[str, Any], bool]:
  """Migrates v1 plaintext OAuth tokens into `SecretStore` and strips disk JSON."""
  hosts = store.get("hosts")
  if not isinstance(hosts, dict):
    return store, False
  migrated = (
      int(store.get("storage_version") or 1) < ONSHAPE_OAUTH_STORAGE_VERSION
  )
  store_obj: Any = None
  new_hosts: dict[str, dict[str, Any]] = {}
  for host_key, raw_entry in hosts.items():
    if not isinstance(raw_entry, Mapping):
      continue
    raw_access = str(raw_entry.get("access_token") or "").strip()
    raw_refresh = str(raw_entry.get("refresh_token") or "").strip()
    entry_base = (
        str(raw_entry.get("base_url") or f"https://{host_key}")
        .strip()
        .rstrip("/")
    )
    access_key_name = _oauth_secret_key(host_key, "access_token")
    refresh_key_name = _oauth_secret_key(host_key, "refresh_token")
    if raw_access or raw_refresh:
      if not entry_base or _normalize_oauth_host_key(entry_base) != host_key:
        raise ValueError(
            f"Mismatched OAuth2 base_url {entry_base!r} for host {host_key!r}."
        )
      if store_obj is None:
        store_obj = _resolve_oauth_secret_store(
            store_path, explicit_oauth_path=explicit_oauth_path
        )
      if raw_access:
        store_obj.set_secret(
            access_key_name, raw_access, allowed_origin=entry_base
        )
      if raw_refresh:
        store_obj.set_secret(
            refresh_key_name, raw_refresh, allowed_origin=entry_base
        )
      migrated = True
    try:
      expires_at_val = float(raw_entry.get("expires_at") or 0.0)
    except (TypeError, ValueError):
      expires_at_val = 0.0
    try:
      updated_at_val = float(raw_entry.get("updated_at") or 0.0)
    except (TypeError, ValueError):
      updated_at_val = 0.0
    clean_entry: dict[str, Any] = {
        "host": host_key,
        "base_url": entry_base,
        "token_type": (
            str(raw_entry.get("token_type") or "Bearer").strip() or "Bearer"
        ),
        "expires_at": expires_at_val,
        "scope": str(raw_entry.get("scope") or "").strip(),
        "token_url": str(raw_entry.get("token_url") or "").strip(),
        "client_id": str(raw_entry.get("client_id") or "").strip(),
        "updated_at": updated_at_val,
        "storage_version": ONSHAPE_OAUTH_STORAGE_VERSION,
        "access_token_secret_key": access_key_name,
        "refresh_token_secret_key": refresh_key_name,
        "has_access_token": bool(
            raw_access or raw_entry.get("has_access_token")
        ),
        "has_refresh_token": bool(
            raw_refresh or raw_entry.get("has_refresh_token")
        ),
    }
    if (
        "access_token" in raw_entry
        or "refresh_token" in raw_entry
        or int(raw_entry.get("storage_version") or 1)
        < ONSHAPE_OAUTH_STORAGE_VERSION
    ):
      migrated = True
    new_hosts[host_key] = clean_entry

  store["hosts"] = new_hosts
  store["storage_version"] = ONSHAPE_OAUTH_STORAGE_VERSION
  if migrated:
    for rewrite_path in rewrite_paths:
      if rewrite_path.is_file():
        _write_oauth_store_atomic(rewrite_path, store)
  return store, migrated


def _read_oauth_store_for_write(
    store_path: pathlib.Path, *, explicit_path: str = ""
) -> dict[str, Any]:
  """Reads OAuth2 store for mutation, migrating legacy/v1 tokens on write."""
  if store_path.is_file():
    store = _read_oauth_store(store_path)
    if _needs_oauth_store_v2_migration(store):
      store, _ = _migrate_v1_oauth_store_locked(
          store,
          store_path,
          explicit_oauth_path=explicit_path,
          rewrite_paths=(store_path,),
      )
    return store
  raw_explicit = (
      explicit_path or os.environ.get("GEMCAD_ONSHAPE_OAUTH_PATH", "")
  ).strip()
  if not raw_explicit:
    legacy = pathlib.Path.home() / ".config" / "gemcad" / "onshape_oauth.json"
    if legacy != store_path and legacy.is_file():
      store = _read_oauth_store(legacy)
      if _needs_oauth_store_v2_migration(store):
        store, _ = _migrate_v1_oauth_store_locked(
            store,
            store_path,
            explicit_oauth_path=explicit_path,
            rewrite_paths=(legacy,),
        )
      return store
  return _read_oauth_store(store_path)


def _write_oauth_store_atomic(
    path_obj: pathlib.Path, data: Mapping[str, Any]
) -> None:
  """Atomically writes OAuth2 store with `0700` dir and `0600` file perms."""
  safe_path = _validate_non_citc_path(path_obj, label="Onshape OAuth2 tokens")
  parent = safe_path.parent
  os.makedirs(parent, mode=0o700, exist_ok=True)
  try:
    os.chmod(parent, 0o700)
  except OSError:
    pass
  payload_bytes = (json.dumps(data, indent=2, sort_keys=True) + "\n").encode(
      "utf-8"
  )
  tmp_path = parent / f".{safe_path.name}.{os.getpid()}.{secrets.token_hex(6)}"
  fd = os.open(
      str(tmp_path),
      os.O_WRONLY | os.O_CREAT | os.O_EXCL,
      0o600,
  )
  try:
    with os.fdopen(fd, "wb") as handle:
      handle.write(payload_bytes)
      handle.flush()
      os.fsync(handle.fileno())
    os.replace(str(tmp_path), str(safe_path))
    try:
      os.chmod(safe_path, 0o600)
    except OSError:
      pass
  except Exception:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def _validate_oauth_bearer_token(token: str, *, label: str) -> str:
  """Validates a non-empty OAuth2 bearer or refresh token string."""
  clean = (token or "").strip()
  if not clean:
    raise ValueError(f"Missing Onshape OAuth2 {label}.")
  if clean.lower() in _INVALID_TOKEN_PLACEHOLDERS:
    raise ValueError(f"Invalid Onshape OAuth2 {label}: placeholder detected.")
  if any(ch.isspace() for ch in clean):
    raise ValueError(
        f"Invalid Onshape OAuth2 {label}: token must not contain whitespace."
    )
  return clean


def is_oauth_token_expired(
    entry: Mapping[str, Any] | None,
    *,
    now: float | None = None,
    skew_s: float = 0.0,
) -> bool:
  """Returns True when an OAuth2 token entry is expired (with optional skew)."""
  if not entry:
    return True
  try:
    expires_at = float(entry.get("expires_at") or 0.0)
  except (TypeError, ValueError):
    expires_at = 0.0
  if expires_at <= 0.0:
    return False
  current_time = time.time() if now is None else float(now)
  return current_time >= (expires_at - float(skew_s))


def save_onshape_oauth_token(
    *,
    base_url: str,
    access_token: str,
    refresh_token: str = "",
    expires_in: float | None = None,
    expires_at: float | None = None,
    token_type: str = "Bearer",
    scope: str = "",
    token_url: str = "",
    client_id: str = "",
    oauth_path: str = "",
    consume_state: str = "",
) -> dict[str, Any]:
  """Persists an Onshape OAuth2 token entry per host with `0600` perms."""
  clean_access = _validate_oauth_bearer_token(
      access_token, label="access_token"
  )
  clean_refresh = (
      _validate_oauth_bearer_token(refresh_token, label="refresh_token")
      if (refresh_token or "").strip()
      else ""
  )
  clean_base = (base_url or get_default_base_url()).strip().rstrip("/")
  host_key = _normalize_oauth_host_key(clean_base)
  if not host_key:
    raise ValueError(f"Invalid Onshape base_url for OAuth2 token: {base_url!r}")
  now = time.time()
  if expires_at is not None:
    resolved_expires_at = float(expires_at)
  elif expires_in is not None:
    resolved_expires_at = now + float(expires_in)
  else:
    resolved_expires_at = 0.0

  store_path = resolve_onshape_oauth_path(oauth_path)
  with _ONSHAPE_OAUTH_LOCK:
    store = _read_oauth_store_for_write(store_path, explicit_path=oauth_path)
    existing = store["hosts"].get(host_key, {})
    store_obj = _resolve_oauth_secret_store(
        store_path, explicit_oauth_path=oauth_path
    )
    access_key_name = _oauth_secret_key(host_key, "access_token")
    refresh_key_name = _oauth_secret_key(host_key, "refresh_token")
    store_obj.set_secret(
        access_key_name, clean_access, allowed_origin=clean_base
    )
    if clean_refresh:
      store_obj.set_secret(
          refresh_key_name, clean_refresh, allowed_origin=clean_base
      )
      effective_refresh = clean_refresh
    else:
      effective_refresh = _load_oauth_token_from_secret_store(
          store_obj, refresh_key_name, clean_base
      )

    meta_entry: dict[str, Any] = {
        "host": host_key,
        "base_url": clean_base,
        "token_type": (token_type or "Bearer").strip() or "Bearer",
        "expires_at": resolved_expires_at,
        "scope": scope.strip() or str(existing.get("scope", "")),
        "token_url": token_url.strip() or str(existing.get("token_url", "")),
        "client_id": client_id.strip() or str(existing.get("client_id", "")),
        "updated_at": now,
        "storage_version": ONSHAPE_OAUTH_STORAGE_VERSION,
        "access_token_secret_key": access_key_name,
        "refresh_token_secret_key": refresh_key_name,
        "has_access_token": True,
        "has_refresh_token": bool(effective_refresh),
    }
    store["storage_version"] = ONSHAPE_OAUTH_STORAGE_VERSION
    store["hosts"][host_key] = meta_entry
    store["default_host"] = host_key
    if consume_state.strip():
      store["pending_pkce"].pop(consume_state.strip(), None)
    store["pending_pkce"] = _prune_pending_pkce(store["pending_pkce"], now=now)
    _write_oauth_store_atomic(store_path, store)

  return {
      **meta_entry,
      "access_token": clean_access,
      "refresh_token": effective_refresh,
      "host_key": host_key,
      "oauth_path": str(store_path),
  }


def load_onshape_oauth_token(
    *,
    base_url: str = "",
    oauth_path: str = "",
    match_exact_host: bool = False,
) -> tuple[dict[str, Any] | None, str, str]:
  """Loads the stored OAuth2 token entry matching `base_url` (or default).

  Automatically migrates legacy v1 plaintext token entries into `SecretStore`
  (origin-bound to each host's Onshape origin) and strips plaintext tokens from
  `onshape_oauth.json` on disk.

  Args:
    base_url: Target Onshape base URL or hostname.
    oauth_path: Optional explicit path to `onshape_oauth.json`.
    match_exact_host: If True, requires an exact host match for `base_url`.

  Returns:
    Tuple `(entry_or_none, resolved_base_url, oauth_path_str)`.
  """
  store_path = resolve_onshape_oauth_path(oauth_path, for_read=True)
  clean_base = (base_url or "").strip().rstrip("/")
  with _ONSHAPE_OAUTH_LOCK:
    store = _read_oauth_store(store_path)
    if store_path.is_file() and _needs_oauth_store_v2_migration(store):
      try:
        store, _ = _migrate_v1_oauth_store_locked(
            store,
            store_path,
            explicit_oauth_path=oauth_path,
            rewrite_paths=(store_path,),
        )
      except (OSError, RuntimeError, ValueError):
        return None, clean_base, str(store_path)

  hosts: dict[str, dict[str, Any]] = store["hosts"]
  host_key = _normalize_oauth_host_key(clean_base)

  matched_host_key = ""
  matched_entry: dict[str, Any] | None = None

  if host_key:
    matched = hosts.get(host_key)
    if matched is not None:
      matched_host_key = host_key
      matched_entry = dict(matched)
    elif match_exact_host:
      return None, clean_base, str(store_path)

  if matched_entry is None and not match_exact_host and not host_key:
    default_host = store.get("default_host", "")
    if default_host and default_host in hosts:
      matched_host_key = default_host
      matched_entry = dict(hosts[default_host])
    elif len(hosts) == 1:
      only_host, only_entry = next(iter(hosts.items()))
      matched_host_key = only_host
      matched_entry = dict(only_entry)

  if matched_entry is None:
    return None, clean_base, str(store_path)

  entry_base = str(matched_entry.get("base_url") or "").strip().rstrip("/")
  if (
      not entry_base
      or _normalize_oauth_host_key(entry_base) != matched_host_key
  ):
    return None, clean_base or entry_base, str(store_path)

  if secret_store is None:
    return None, clean_base or entry_base, str(store_path)
  normalized_requested = (
      clean_base
      if (not clean_base or "://" in clean_base)
      else f"https://{clean_base}"
  )
  try:
    entry_origin = secret_store.origin_from_url(entry_base)
    if normalized_requested:
      requested_origin = secret_store.origin_from_url(normalized_requested)
      if entry_origin != requested_origin:
        return None, clean_base, str(store_path)
  except ValueError:
    return None, clean_base or entry_base, str(store_path)

  try:
    store_obj = _resolve_oauth_secret_store(
        store_path, explicit_oauth_path=oauth_path
    )
  except (OSError, RuntimeError, ValueError):
    return None, entry_base, str(store_path)

  canonical_access_sk = _oauth_secret_key(matched_host_key, "access_token")
  canonical_refresh_sk = _oauth_secret_key(matched_host_key, "refresh_token")
  raw_access_sk = str(
      matched_entry.get("access_token_secret_key") or ""
  ).strip()
  raw_refresh_sk = str(
      matched_entry.get("refresh_token_secret_key") or ""
  ).strip()
  if (raw_access_sk and raw_access_sk != canonical_access_sk) or (
      raw_refresh_sk and raw_refresh_sk != canonical_refresh_sk
  ):
    return None, entry_base, str(store_path)

  access_tok = _load_oauth_token_from_secret_store(
      store_obj, canonical_access_sk, entry_base
  )
  refresh_tok = _load_oauth_token_from_secret_store(
      store_obj, canonical_refresh_sk, entry_base
  )
  if not access_tok and not refresh_tok:
    return None, entry_base, str(store_path)

  matched_entry["access_token"] = access_tok
  matched_entry["refresh_token"] = refresh_tok
  return matched_entry, entry_base, str(store_path)


def generate_pkce_pair() -> tuple[str, str]:
  """Generates an RFC 7636 PKCE `(code_verifier, code_challenge)` S256 pair."""
  code_verifier = secrets.token_urlsafe(64)
  digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
  code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
  return code_verifier, code_challenge


def build_onshape_oauth_authorize_url(
    *,
    base_url: str = "",
    client_id: str = "",
    redirect_uri: str = "",
    authorize_url: str = "",
    token_url: str = "",
    scope: str = "",
    state: str = "",
    oauth_path: str = "",
    app_config_path: str = "",
    allow_public_onshape: bool = False,
    persist_state: bool = True,
) -> dict[str, Any]:
  """Builds an Onshape OAuth2 PKCE (`S256`) authorization URL and stores state.

  Args:
    base_url: Target Onshape base URL (defaults to `get_default_base_url()`).
    client_id: Optional OAuth2 client ID (overrides env/file config).
    redirect_uri: Optional OAuth2 redirect URI (overrides env/file config).
    authorize_url: Optional OAuth2 authorization endpoint URL override.
    token_url: Optional OAuth2 token endpoint URL override.
    scope: Optional space-delimited OAuth2 scopes.
    state: Must remain empty; CSRF state is generated strictly on the server and
      any caller-supplied value is rejected with `ValueError`.
    oauth_path: Optional explicit `onshape_oauth.json` path.
    app_config_path: Optional explicit `onshape_oauth_app.json` path.
    allow_public_onshape: Must remain False for internal enterprise policy.
    persist_state: If True, stores the pending PKCE verifier keyed by `state` in
      the owner-only (`0600`) OAuth store for later code exchange.

  Returns:
    Dict with `authorize_url`, `oauth_authorize_url`, `state`, `code_challenge`,
    `code_challenge_method`, `redirect_uri`, `base_url`, `token_url`, and
    `client_id`.

  Raises:
    ValueError: If `client_id` is missing, `state` is caller-supplied, or
      `oauth_path` points into CitC.
    OnshapeApiError: If `base_url` violates host policy.
  """
  clean_base = (base_url or get_default_base_url()).strip().rstrip("/")
  _check_onshape_host_policy(
      clean_base,
      allow_public_onshape=allow_public_onshape,
      require_base_only=True,
  )
  app_cfg = load_onshape_oauth_app_config(
      client_id=client_id,
      redirect_uri=redirect_uri,
      authorize_url=authorize_url,
      token_url=token_url,
      scope=scope,
      app_config_path=app_config_path,
  )
  eff_client_id = app_cfg["client_id"]
  if not eff_client_id:
    raise ValueError(
        "Missing Onshape OAuth2 client_id. Set GEMCAD_ONSHAPE_OAUTH_CLIENT_ID "
        "or configure ~/.config/gemcad/onshape_oauth_app.json."
    )
  eff_redirect = app_cfg["redirect_uri"]
  eff_scope = app_cfg["scope"]
  eff_auth_url, eff_token_url = _resolve_oauth_endpoints(clean_base, app_cfg)
  _check_onshape_host_policy(
      eff_auth_url, allow_public_onshape=allow_public_onshape
  )
  _check_onshape_host_policy(
      eff_token_url, allow_public_onshape=allow_public_onshape
  )

  code_verifier, code_challenge = generate_pkce_pair()
  if str(state or "").strip():
    raise ValueError(
        "Caller-supplied OAuth2 `state` override is not permitted; CSRF state"
        " is generated strictly on the server."
    )
  resolved_state = secrets.token_urlsafe(32)

  query: dict[str, str] = {
      "response_type": "code",
      "client_id": eff_client_id,
      "redirect_uri": eff_redirect,
      "code_challenge": code_challenge,
      "code_challenge_method": "S256",
      "state": resolved_state,
  }
  if eff_scope:
    query["scope"] = eff_scope

  sep = "&" if "?" in eff_auth_url else "?"
  full_authorize_url = f"{eff_auth_url}{sep}{urllib.parse.urlencode(query)}"

  if persist_state:
    store_path = resolve_onshape_oauth_path(oauth_path)
    now = time.time()
    with _ONSHAPE_OAUTH_LOCK:
      store = _read_oauth_store_for_write(store_path, explicit_path=oauth_path)
      pending = _prune_pending_pkce(store["pending_pkce"], now=now)
      pending[resolved_state] = {
          "code_verifier": code_verifier,
          "code_challenge": code_challenge,
          "redirect_uri": eff_redirect,
          "base_url": clean_base,
          "token_url": eff_token_url,
          "client_id": eff_client_id,
          "scope": eff_scope,
          "created_at": now,
      }
      store["pending_pkce"] = _prune_pending_pkce(pending, now=now)
      _write_oauth_store_atomic(store_path, store)

  return {
      "authorize_url": full_authorize_url,
      "oauth_authorize_url": full_authorize_url,
      "state": resolved_state,
      "code_challenge": code_challenge,
      "code_challenge_method": "S256",
      "redirect_uri": eff_redirect,
      "base_url": clean_base,
      "token_url": eff_token_url,
      "client_id": eff_client_id,
      "scope": eff_scope,
  }


def build_onshape_oauth2_guidance(
    *,
    base_url: str = "",
    oauth_path: str = "",
    app_config_path: str = "",
    allow_public_onshape: bool = False,
) -> dict[str, Any]:
  """Returns OAuth2 setup/login guidance and PKCE authorize URL if ready."""
  clean_base = (base_url or get_default_base_url()).strip().rstrip("/")
  app_cfg = load_onshape_oauth_app_config(app_config_path=app_config_path)
  app_configured = bool(app_cfg["client_id"])
  if _is_external_mode():
    summary_text = (
        "Native Onshape OAuth2 (Authorization Code + PKCE S256 + refresh"
        " token) supports Onshape orgs and accounts with API keys disabled."
    )
  else:
    summary_text = (
        "Native Onshape OAuth2 (Authorization Code + PKCE S256 + "
        "refresh token) supports enterprise orgs with API keys disabled "
        "(e.g. cad.onshape.com, google-css.onshape.com)."
    )
  guidance: dict[str, Any] = {
      "oauth_app_configured": app_configured,
      "oauth2_guidance": {
          "summary": summary_text,
          "token_store_path": "~/.config/gemcad/onshape_oauth.json",
          "token_store_env": "GEMCAD_ONSHAPE_OAUTH_PATH",
          "app_config_path": "~/.config/gemcad/onshape_oauth_app.json",
          "app_config_env_vars": [
              "GEMCAD_ONSHAPE_OAUTH_CLIENT_ID",
              "GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET",
              "GEMCAD_ONSHAPE_OAUTH_REDIRECT_URI",
          ],
          "steps": [
              (
                  "1. Configure GEMCAD_ONSHAPE_OAUTH_CLIENT_ID (or "
                  "~/.config/gemcad/onshape_oauth_app.json)."
              ),
              (
                  "2. Call onshape_entitlement_audit(action='oauth_start', "
                  f"base_url='{clean_base}') to obtain a PKCE S256 login URL."
              ),
              (
                  "3. Open the URL, authorize, enter the callback code via"
                  " `gemcad_manage_secrets` (key `'onshape.oauth_code'`) or"
                  " `GEMCAD_ONSHAPE_OAUTH_CODE`, and call"
                  " onshape_entitlement_audit(action='oauth_exchange_code',"
                  " state='<state>')."
              ),
          ],
      },
  }
  if app_configured:
    try:
      auth_info = build_onshape_oauth_authorize_url(
          base_url=clean_base,
          oauth_path=oauth_path,
          app_config_path=app_config_path,
          allow_public_onshape=allow_public_onshape,
          persist_state=True,
      )
    except OSError:
      auth_info = build_onshape_oauth_authorize_url(
          base_url=clean_base,
          oauth_path=oauth_path,
          app_config_path=app_config_path,
          allow_public_onshape=allow_public_onshape,
          persist_state=False,
      )
    except (ValueError, OnshapeApiError):
      auth_info = None
    if auth_info is not None:
      guidance["oauth_authorize_url"] = auth_info["oauth_authorize_url"]
      guidance["oauth_state"] = auth_info["state"]
      guidance["oauth_code_challenge"] = auth_info["code_challenge"]
      guidance["oauth_code_challenge_method"] = "S256"
  return guidance


def discover_onshape_credentials(
    *,
    creds_path: str = "",
    access_key: str = "",
    secret_key: str = "",
    base_url: str = "",
    oauth_path: str = "",
    app_config_path: str = "",
) -> dict[str, Any]:
  """Discovers Onshape HMAC API key or OAuth2 Bearer credentials.

  Checks in priority order:
    1. Existing API keys (`access_key` + `secret_key` via args, env vars
       `ONSHAPE_ACCESS_KEY`/`ONSHAPE_SECRET_KEY`, explicit `creds_path` /
       `ONSHAPE_CREDENTIALS_PATH`, `~/.onshape_client_config.yaml`,
       `~/.onshape_credentials.json`, or `~/.onshape_env`).
    2. Native OAuth2 per-host Bearer token store (`~/.config/gemcad/`
       `onshape_oauth.json` or `GEMCAD_ONSHAPE_OAUTH_PATH`) matching target
       `base_url` (or default host when `base_url` is unset).
    3. Neither present: returns `status="needs_credentials"` with both API key
       guidance and OAuth2 PKCE setup/login guidance.

  Args:
    creds_path: Optional explicit HMAC credentials file path.
    access_key: Optional explicit HMAC access key.
    secret_key: Optional explicit HMAC secret key.
    base_url: Optional target Onshape base URL.
    oauth_path: Optional explicit OAuth2 token store file path.
    app_config_path: Optional explicit OAuth2 app config file path.

  Returns:
    Sanitized dict with `status`, `configured`, `auth_mode`, `access_key`,
    `secret_key`, `base_url`, `source`, `oauth_configured`,
    `oauth_app_configured`, `oauth_expires_in_s`, `oauth_mcp_configured`, and
    `error` (if invalid).
  """
  home = pathlib.Path.home()
  explicit = (
      creds_path or os.environ.get("ONSHAPE_CREDENTIALS_PATH", "")
  ).strip()
  ak = (
      access_key
      or os.environ.get("ONSHAPE_ACCESS_KEY", "")
      or os.environ.get("ONSHAPE_API_ACCESS_KEY", "")
  ).strip()
  sk = (
      secret_key
      or os.environ.get("ONSHAPE_SECRET_KEY", "")
      or os.environ.get("ONSHAPE_API_SECRET_KEY", "")
  ).strip()
  bu = (base_url or os.environ.get("ONSHAPE_BASE_URL", "")).strip()
  explicit_base_provided = bool(bu)
  source = "environment" if (ak and sk) else ""

  if not (ak and sk) and not explicit:
    store_ak = _get_secret_store_value("onshape.access_key")
    store_sk = _get_secret_store_value("onshape.secret_key")
    if store_ak and store_sk:
      ak = ak or store_ak
      sk = sk or store_sk
      source = source or "secret_store:onshape"

  candidates: list[tuple[str, pathlib.Path]] = []
  if explicit:
    candidates.append(("explicit_file", pathlib.Path(explicit).expanduser()))
  else:
    candidates.extend([
        ("yaml_config", home / ".onshape_client_config.yaml"),
        ("json_creds", home / ".onshape_credentials.json"),
        ("env_file", home / ".onshape_env"),
    ])

  load_error = ""
  for label, path_obj in candidates:
    if ak and sk and bu:
      break
    if not path_obj.is_file():
      continue
    try:
      if path_obj.suffix.lower() in (".yaml", ".yml"):
        parsed = _load_yaml_config(str(path_obj))
      elif path_obj.suffix.lower() == ".json":
        parsed = _load_json_creds(str(path_obj))
      else:
        parsed = _load_env_file(str(path_obj))
      if not ak and parsed.get("access_key"):
        ak = parsed["access_key"].strip()
        source = source or f"{label}:{path_obj.name}"
      if not sk and parsed.get("secret_key"):
        sk = parsed["secret_key"].strip()
        source = source or f"{label}:{path_obj.name}"
      if not bu and parsed.get("base_url"):
        bu = parsed["base_url"].strip()
        explicit_base_provided = True
    except (OSError, ValueError) as err:
      load_error = str(err)

  oauth_tokens_path = home / ".gemini" / "antigravity" / "mcp_oauth_tokens.json"
  oauth_mcp_configured = False
  if oauth_tokens_path.is_file():
    try:
      raw_tok = oauth_tokens_path.read_text(encoding="utf-8")
      oauth_mcp_configured = "fs-mcp.labs.onshape.app" in raw_tok
    except OSError:
      pass

  resolved_base = (bu or get_default_base_url()).strip().rstrip("/")
  configured = False
  auth_mode = "none"
  validation_error = load_error
  if ak and sk:
    try:
      ak, sk = validate_api_tokens(ak, sk)
      configured = True
      auth_mode = "hmac"
    except ValueError as err:
      validation_error = str(err)

  app_cfg = load_onshape_oauth_app_config(app_config_path=app_config_path)
  oauth_app_configured = bool(app_cfg["client_id"])
  oauth_entry: dict[str, Any] | None = None
  resolved_oauth_path = ""
  oauth_base = ""
  try:
    oauth_entry, oauth_base, resolved_oauth_path = load_onshape_oauth_token(
        base_url=bu if explicit_base_provided else "",
        oauth_path=oauth_path,
        match_exact_host=explicit_base_provided,
    )
  except (ValueError, RuntimeError, OSError) as err:
    if not validation_error:
      validation_error = str(err)

  now = time.time()
  oauth_access_token = ""
  oauth_refresh_token = ""
  oauth_expires_at = 0.0
  oauth_expires_in_s: int | None = None
  oauth_expired = False
  oauth_has_refresh_token = False
  oauth_configured = False
  oauth_token_url = ""

  if oauth_entry is not None:
    raw_access = str(oauth_entry.get("access_token") or "").strip()
    raw_refresh = str(oauth_entry.get("refresh_token") or "").strip()
    try:
      oauth_expires_at = float(oauth_entry.get("expires_at") or 0.0)
    except (TypeError, ValueError):
      oauth_expires_at = 0.0
    if oauth_expires_at > 0.0:
      oauth_expires_in_s = int(round(oauth_expires_at - now))
    oauth_expired = is_oauth_token_expired(oauth_entry, now=now, skew_s=0.0)
    oauth_has_refresh_token = bool(raw_refresh)
    if raw_access and (not oauth_expired or oauth_has_refresh_token):
      oauth_access_token = raw_access
      oauth_refresh_token = raw_refresh
      oauth_configured = True
      oauth_token_url = str(oauth_entry.get("token_url") or "").strip()
    elif raw_access and oauth_expired and not oauth_has_refresh_token:
      if not configured:
        validation_error = (
            "Stored Onshape OAuth2 access token is expired and has no "
            "refresh_token; re-authenticate via OAuth2."
        )

  # Waterfall step 2: OAuth2 Bearer credentials when API keys are absent.
  if not configured and oauth_configured:
    configured = True
    auth_mode = "oauth2"
    source = "oauth2"
    if oauth_base:
      resolved_base = oauth_base.rstrip("/")
    validation_error = ""

  _, default_token_url = _resolve_oauth_endpoints(resolved_base, app_cfg)
  eff_token_url = oauth_token_url or default_token_url
  eff_client_id = (
      str((oauth_entry or {}).get("client_id") or "").strip()
      or app_cfg["client_id"]
  )

  result: dict[str, Any] = {
      "status": "ok" if configured else "needs_credentials",
      "configured": configured,
      "auth_mode": auth_mode,
      "access_key": ak if auth_mode == "hmac" else "",
      "secret_key": sk if auth_mode == "hmac" else "",
      "base_url": resolved_base,
      "source": source or "unconfigured",
      "oauth_configured": oauth_configured,
      "oauth_app_configured": oauth_app_configured,
      "oauth_access_token": oauth_access_token if auth_mode == "oauth2" else "",
      "oauth_refresh_token": (
          oauth_refresh_token if auth_mode == "oauth2" else ""
      ),
      "oauth_expires_at": oauth_expires_at if oauth_entry is not None else 0.0,
      "oauth_expires_in_s": oauth_expires_in_s,
      "oauth_expired": oauth_expired,
      "oauth_has_refresh_token": oauth_has_refresh_token,
      "oauth_path": resolved_oauth_path,
      "oauth_token_url": eff_token_url,
      "oauth_client_id": eff_client_id,
      "oauth_client_secret": app_cfg["client_secret"],
      "oauth_redirect_uri": app_cfg["redirect_uri"],
      "oauth_mcp_configured": oauth_mcp_configured,
      "error": validation_error,
  }
  if not configured:
    result["error_code"] = ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE
    result["remediation"] = get_credentials_remediation()
    result.update(
        build_onshape_oauth2_guidance(
            base_url=resolved_base,
            oauth_path=oauth_path,
            app_config_path=app_config_path,
        )
    )
    if oauth_mcp_configured:
      result.update(build_onshape_keyless_guidance(True))
  return result


def save_onshape_yaml_config(
    *,
    access_key: str,
    secret_key: str,
    base_url: str = "",
    config_path: str = "",
) -> str:
  """Writes Onshape HMAC credentials to ~/.onshape_client_config.yaml (0600)."""
  ak, sk = validate_api_tokens(access_key, secret_key)
  clean_base = (base_url or get_default_base_url()).strip().rstrip("/")
  target = pathlib.Path(
      config_path or (pathlib.Path.home() / ".onshape_client_config.yaml")
  ).expanduser()
  target.parent.mkdir(parents=True, exist_ok=True)
  content = (
      "default_stack: enterprise\n"
      "enterprise:\n"
      f"  base_url: '{clean_base}'\n"
      f"  access_key: '{ak}'\n"
      f"  secret_key: '{sk}'\n"
  )
  target.write_text(content, encoding="utf-8")
  try:
    os.chmod(target, 0o600)
  except OSError:
    pass
  return str(target)


def _extract_error_violation(item: Mapping[str, Any]) -> dict[str, Any]:
  """Extracts concise validation fields from one Onshape error item."""
  entry: dict[str, Any] = {}
  msg = (
      item.get("message")
      or item.get("errorMessage")
      or item.get("detail")
      or item.get("error")
  )
  if msg is not None and str(msg).strip():
    entry["message"] = str(msg).strip()
  bt_type = item.get("btType")
  if bt_type is not None and str(bt_type).strip():
    entry["btType"] = str(bt_type).strip()
  field_path = item.get("path") or item.get("propertyPath") or item.get("field")
  if field_path is not None and str(field_path).strip():
    entry["path"] = str(field_path).strip()
  if "invalidValue" in item:
    entry["invalidValue"] = item["invalidValue"]
  return entry


def parse_onshape_api_error_body(
    body: str, *, status_code: int = 0
) -> dict[str, Any]:
  """Parses an Onshape JSON error body into concise diagnostic fields.

  Extracts `message`, `btType`, `status`, `code`, `path`, `invalidValue`, and
  up to 5 nested `violations` / `parameterViolations` / `errors` items.

  Args:
    body: Raw HTTP response body text from Onshape.
    status_code: HTTP status code from the response, used if JSON omits
      `status`.

  Returns:
    Concise dict of extracted error fields, or `{}` if `body` is not a JSON
    object/array of error objects.
  """
  raw = (body or "").strip()
  if not raw.startswith(("{", "[")):
    return {}
  try:
    parsed = json.loads(raw)
  except ValueError:
    return {}
  if isinstance(parsed, list):
    if not parsed or not isinstance(parsed[0], Mapping):
      return {}
    parsed = {"violations": parsed}
  if not isinstance(parsed, Mapping):
    return {}

  details = _extract_error_violation(parsed)
  status_val = parsed.get("status")
  if isinstance(status_val, int):
    details["status"] = status_val
  elif status_code:
    details["status"] = status_code
  code_val = parsed.get("code")
  if code_val not in (None, ""):
    details["code"] = code_val

  raw_violations = (
      parsed.get("violations")
      or parsed.get("parameterViolations")
      or parsed.get("errors")
  )
  if isinstance(raw_violations, Sequence) and not isinstance(
      raw_violations, (str, bytes)
  ):
    violations: list[dict[str, Any]] = []
    for item in raw_violations[:5]:
      if isinstance(item, Mapping):
        extracted = _extract_error_violation(item)
        if extracted:
          violations.append(extracted)
    if violations:
      details["violations"] = violations
      first = violations[0]
      if "path" not in details and "path" in first:
        details["path"] = first["path"]
      if "invalidValue" not in details and "invalidValue" in first:
        details["invalidValue"] = first["invalidValue"]
      if "message" not in details and "message" in first:
        details["message"] = first["message"]
  return details


def _format_onshape_api_error(
    method: str,
    path: str,
    status: int,
    raw_body: str,
    details: Mapping[str, Any],
    hint: str = "",
) -> str:
  """Formats a concise human/model-readable Onshape API error string."""
  parts: list[str] = []
  msg = str(details.get("message") or "").strip()
  if msg:
    parts.append(msg)
  if details.get("btType"):
    parts.append(f"btType={details['btType']}")
  if details.get("path"):
    parts.append(f"path={details['path']}")
  if "invalidValue" in details:
    parts.append(f"invalidValue={details['invalidValue']!r}")
  if details.get("code") not in (None, ""):
    parts.append(f"code={details['code']}")
  summary = " | ".join(parts) if parts else raw_body[:1200]
  if not hint and status == 403:
    if "resource does not exist" in summary.lower():
      hint = (
          " (Onshape returns HTTP 403 for deleted or non-existent documents,"
          " workspaces, or elements as well as missing permissions; verify IDs"
          " and element kind via onshape_list_documents_and_elements.)"
      )
    elif method.upper() in (
        "POST",
        "PUT",
        "PATCH",
        "DELETE",
    ):
      hint = (
          " (HTTP 403 on write operations even for document owners usually"
          " indicates a read-only Onshape API key or OAuth2 token lacking write"
          " scope; verify key write permissions in the Onshape Developer"
          " Portal.)"
      )
  return (
      f"Onshape API Error ({status}) on {method.upper()} {path}:"
      f" {summary}{hint}"
  )


def _attach_api_error_fields(
    payload: dict[str, Any], err: Exception
) -> dict[str, Any]:
  """Attaches structured `OnshapeApiError` diagnostics to an error dict."""
  if isinstance(err, OnshapeApiError):
    if err.status_code:
      payload["http_status"] = err.status_code
    if err.error_code:
      payload["error_code"] = err.error_code
    if err.needs_setup:
      payload["needs_setup"] = True
    if err.remediation:
      payload["remediation"] = err.remediation
    if err.api_error_details:
      payload["api_error_details"] = err.api_error_details
  return payload


class OnshapeApiError(RuntimeError):
  """Raised when an Onshape REST request fails."""

  def __init__(
      self,
      message: str,
      status_code: int = 0,
      body: str = "",
      *,
      error_code: str = "",
      needs_setup: bool = False,
      remediation: str = "",
      api_error_details: Mapping[str, Any] | None = None,
  ) -> None:
    super().__init__(message)
    self.status_code = status_code
    self.body = body
    self.error_code = error_code
    self.needs_setup = needs_setup
    self.remediation = remediation
    self.api_error_details: dict[str, Any] = (
        dict(api_error_details) if api_error_details else {}
    )


def _build_pinned_onshape_opener() -> urllib.request.OpenerDirector:
  """Builds an IP-pinned no-redirect urllib opener honoring `_CA_BUNDLE`."""
  ce = _require_connector_engine()
  ctx = (
      ssl.create_default_context(cafile=_CA_BUNDLE)
      if os.path.isfile(_CA_BUNDLE)
      else None
  )
  return ce.build_pinned_opener(
      ssl_context=ctx, redirect_handler=_NoRedirectHandler()
  )


def _open_pinned_http(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str],
    data: bytes | None,
    timeout: float,
    opener: Any,
    allow_loopback: bool = False,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    secrets_to_redact: Sequence[str] = (),
    error_context: str = "Onshape",
    needs_setup_on_error: bool = False,
    on_before_open: Callable[[], None] | None = None,
) -> tuple[int, dict[str, str], bytes]:
  """Validates SSRF/DNS, builds a pinned request, and executes one HTTP call."""
  pinned_ips = _validate_and_pin_url(
      url,
      allow_loopback=allow_loopback,
      resolve_host_fn=resolve_host_fn,
      secrets_to_redact=secrets_to_redact,
  )
  ce = _require_connector_engine()
  req = ce.make_pinned_request(
      url,
      data=data,
      headers=dict(headers),
      method=method.upper(),
      pinned_ips=pinned_ips,
  )
  if on_before_open is not None:
    on_before_open()
  safe_url = _strip_url_query(url)
  rem = get_credentials_remediation() if needs_setup_on_error else ""
  try:
    with opener.open(req, timeout=timeout) as resp:
      return (
          int(resp.status),
          {k.lower(): v for k, v in resp.headers.items()},
          resp.read(),
      )
  except urllib.error.HTTPError as http_err:
    try:
      body_bytes = http_err.read() if http_err.fp else b""
    finally:
      http_err.close()
    return (
        int(http_err.code),
        {k.lower(): v for k, v in http_err.headers.items()},
        body_bytes,
    )
  except ce.ConnectorError as conn_err:
    raise OnshapeApiError(
        f"Blocked {error_context} request ({safe_url}):"
        f" {_scrub_error_text(str(conn_err), secrets_to_redact)}",
        error_code="onshape_ssrf_blocked",
        needs_setup=needs_setup_on_error,
        remediation=rem,
    ) from conn_err
  except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
    raise OnshapeApiError(
        f"Network error contacting {error_context} ({safe_url}):"
        f" {_scrub_error_text(str(err), secrets_to_redact)}",
        needs_setup=needs_setup_on_error,
        remediation=rem,
    ) from err


def _post_oauth_token_form(
    token_url: str,
    form_fields: Mapping[str, str],
    *,
    timeout: float = 30.0,
    allow_public_onshape: bool = False,
    allow_loopback: bool = False,
    resolve_host_fn: Callable[[str, int], list[str]] | None = None,
    opener: Any = None,
) -> dict[str, Any]:
  """Posts a form-encoded OAuth2 token request over an IP-pinned connection."""
  _check_onshape_host_policy(
      token_url,
      allow_public_onshape=allow_public_onshape,
      allow_loopback=allow_loopback,
  )
  form_secrets = tuple(
      val
      for key in ("code", "code_verifier", "client_secret", "refresh_token")
      if (val := str(form_fields.get(key) or "").strip())
  )
  encoded = urllib.parse.urlencode(
      {k: v for k, v in form_fields.items() if v}
  ).encode("utf-8")
  status, _, body_bytes = _open_pinned_http(
      "POST",
      token_url,
      headers={
          "Content-Type": "application/x-www-form-urlencoded",
          "Accept": "application/json",
          "User-Agent": "GemCAD-OnshapeAdapter/1.0",
      },
      data=encoded,
      timeout=timeout,
      opener=(opener if opener is not None else _build_pinned_onshape_opener()),
      allow_loopback=allow_loopback,
      resolve_host_fn=resolve_host_fn,
      secrets_to_redact=form_secrets,
      error_context="Onshape OAuth2 token endpoint",
      needs_setup_on_error=True,
  )

  raw_text = body_bytes.decode("utf-8", errors="replace").strip()
  parsed: dict[str, Any] = {}
  if raw_text.startswith("{"):
    try:
      loaded = json.loads(raw_text)
      if isinstance(loaded, Mapping):
        parsed = dict(loaded)
    except ValueError:
      pass

  error_secrets = form_secrets + tuple(
      val
      for key in ("access_token", "refresh_token", "client_secret")
      if (val := str(parsed.get(key) or "").strip())
  )
  if status < 200 or status >= 300:
    redacted_raw = _scrub_error_text(raw_text, error_secrets)
    try:
      redacted_loaded = json.loads(redacted_raw) if redacted_raw else {}
    except ValueError:
      redacted_loaded = parsed
    redacted_parsed = (
        _redact_payload(redacted_loaded, error_secrets)
        if isinstance(redacted_loaded, Mapping)
        else {}
    )
    err_code = str(redacted_parsed.get("error") or "").strip()
    err_desc = str(
        redacted_parsed.get("error_description")
        or redacted_parsed.get("message")
        or ""
    ).strip()
    detail = (
        f"{err_code}: {err_desc}".strip(": ")
        if (err_code or err_desc)
        else redacted_raw[:800]
    )
    raise OnshapeApiError(
        f"Onshape OAuth2 token endpoint error ({status}) at"
        f" {_strip_url_query(token_url)}: {detail}",
        status_code=status,
        body=redacted_raw[:1200],
        error_code=err_code or "onshape_oauth_token_error",
        needs_setup=True,
        remediation=get_credentials_remediation(),
        api_error_details=redacted_parsed or None,
    )

  if not parsed or not str(parsed.get("access_token") or "").strip():
    raise OnshapeApiError(
        "Onshape OAuth2 token endpoint returned no `access_token`.",
        status_code=status,
        body=_scrub_error_text(raw_text, error_secrets)[:1200],
        error_code="onshape_oauth_invalid_response",
        needs_setup=True,
    )
  return parsed


def exchange_onshape_oauth_code(
    *,
    code: str,
    state: str = "",
    code_verifier: str = "",
    base_url: str = "",
    redirect_uri: str = "",
    client_id: str = "",
    client_secret: str = "",
    token_url: str = "",
    oauth_path: str = "",
    app_config_path: str = "",
    allow_public_onshape: bool = False,
) -> dict[str, Any]:
  """Exchanges an OAuth2 authorization code (+ PKCE verifier) for tokens.

  Validates `state` against pending PKCE entries saved by
  `build_onshape_oauth_authorize_url()`, exchanges the code at the token
  endpoint, and atomically persists the resulting tokens per host (`0600`).

  Args:
    code: Authorization code returned by the Onshape OAuth2 callback.
    state: CSRF state returned by the OAuth2 callback (matched against pending
      PKCE state).
    code_verifier: Optional explicit PKCE verifier (required only if `state` is
      omitted).
    base_url: Optional target Onshape Enterprise base URL.
    redirect_uri: Optional OAuth2 redirect URI override.
    client_id: Optional OAuth2 client ID override.
    client_secret: Optional OAuth2 client secret override.
    token_url: Optional OAuth2 token endpoint URL override.
    oauth_path: Optional explicit `onshape_oauth.json` path.
    app_config_path: Optional explicit `onshape_oauth_app.json` path.
    allow_public_onshape: Must stay False for Google business data.

  Returns:
    Sanitized OAuth2 auth summary (never returns raw access/refresh tokens).

  Raises:
    ValueError: If `code` is missing, `state` is invalid/expired, `base_url`
      does not match the origin bound to `state`, or `client_id` is missing.
    RuntimeError: If `secret_store` is unavailable to verify origin bindings.
    OnshapeApiError: If host policy is violated or token exchange fails.
  """
  clean_code = (code or "").strip()
  if not clean_code:
    raise ValueError("Missing OAuth2 authorization `code`.")

  clean_state = (state or "").strip()
  clean_verifier = (code_verifier or "").strip()
  store_path = resolve_onshape_oauth_path(oauth_path, for_read=True)
  pending_record: dict[str, Any] | None = None

  if clean_state:
    with _ONSHAPE_OAUTH_LOCK:
      store = _read_oauth_store(store_path)
      matched_state_key = ""
      raw_pending: Any = None
      for candidate_state, candidate_rec in store["pending_pkce"].items():
        if hmac.compare_digest(str(candidate_state), clean_state):
          matched_state_key = str(candidate_state)
          raw_pending = candidate_rec
          break
      if not matched_state_key or not isinstance(raw_pending, Mapping):
        raise ValueError(
            "Invalid or expired OAuth2 `state` parameter. Start a fresh PKCE "
            "login via onshape_entitlement_audit(action='oauth_start')."
        )
      pending_record = dict(raw_pending)
      pending_base = (
          str(pending_record.get("base_url") or "").strip().rstrip("/")
      )
      if not pending_base:
        raise ValueError(
            "Pending OAuth2 `state` record is missing a bound `base_url`."
        )
      caller_base = (base_url or "").strip().rstrip("/")
      if caller_base:
        if secret_store is None:
          raise RuntimeError(
              "GemCAD SecretStore is unavailable; cannot verify OAuth2 origin."
          )
        if secret_store.origin_from_url(
            caller_base
        ) != secret_store.origin_from_url(pending_base):
          raise ValueError(
              "OAuth2 `base_url` does not match the origin bound to `state`."
          )
      # Consume pending PKCE state atomically BEFORE the HTTP token POST to
      # prevent concurrent replay races.
      store["pending_pkce"].pop(matched_state_key, None)
      store["pending_pkce"] = _prune_pending_pkce(store["pending_pkce"])
      if store_path.is_file():
        _write_oauth_store_atomic(store_path, store)
    clean_state = matched_state_key
    if not clean_verifier:
      clean_verifier = str(pending_record.get("code_verifier") or "").strip()
  elif not clean_verifier:
    raise ValueError(
        "OAuth2 code exchange requires `state` (from oauth_start) or an "
        "explicit PKCE `code_verifier`."
    )

  if not clean_verifier:
    raise ValueError("Missing PKCE `code_verifier` for OAuth2 code exchange.")

  if pending_record is not None:
    eff_base = str(pending_record.get("base_url") or "").strip().rstrip("/")
  else:
    eff_base = ((base_url or "").strip() or get_default_base_url()).rstrip("/")
  _check_onshape_host_policy(
      eff_base,
      allow_public_onshape=allow_public_onshape,
      require_base_only=True,
  )

  app_cfg = load_onshape_oauth_app_config(
      client_id=client_id or str((pending_record or {}).get("client_id") or ""),
      client_secret=client_secret,
      redirect_uri=redirect_uri
      or str((pending_record or {}).get("redirect_uri") or ""),
      token_url=token_url or str((pending_record or {}).get("token_url") or ""),
      app_config_path=app_config_path,
  )
  eff_client_id = app_cfg["client_id"]
  if not eff_client_id:
    raise ValueError(
        "Missing Onshape OAuth2 client_id. Set GEMCAD_ONSHAPE_OAUTH_CLIENT_ID "
        "or configure ~/.config/gemcad/onshape_oauth_app.json."
    )
  _, eff_token_url = _resolve_oauth_endpoints(eff_base, app_cfg)

  form: dict[str, str] = {
      "grant_type": "authorization_code",
      "code": clean_code,
      "client_id": eff_client_id,
      "redirect_uri": app_cfg["redirect_uri"],
      "code_verifier": clean_verifier,
  }
  if app_cfg["client_secret"]:
    form["client_secret"] = app_cfg["client_secret"]

  token_resp = _post_oauth_token_form(
      eff_token_url,
      form,
      allow_public_onshape=allow_public_onshape,
  )
  raw_expires = token_resp.get("expires_in")
  expires_in: float | None = None
  if raw_expires is not None:
    try:
      expires_in = float(raw_expires)
    except (TypeError, ValueError):
      expires_in = 3600.0
  else:
    expires_in = 3600.0

  saved = save_onshape_oauth_token(
      base_url=eff_base,
      access_token=str(token_resp["access_token"]),
      refresh_token=str(token_resp.get("refresh_token") or ""),
      expires_in=expires_in,
      token_type=str(token_resp.get("token_type") or "Bearer"),
      scope=str(token_resp.get("scope") or app_cfg["scope"]),
      token_url=eff_token_url,
      client_id=eff_client_id,
      oauth_path=oauth_path,
      consume_state="",
  )
  expires_in_s = (
      int(round(float(saved["expires_at"]) - time.time()))
      if float(saved.get("expires_at") or 0.0) > 0.0
      else None
  )
  return {
      "status": "ok",
      "configured": True,
      "credentials_configured": True,
      "ready_for_api_calls": True,
      "needs_setup": False,
      "credential_source": "oauth2",
      "auth_mode": "oauth2",
      "oauth_configured": True,
      "oauth_expires_in_s": expires_in_s,
      "has_refresh_token": bool(saved.get("refresh_token")),
      "base_url": saved["base_url"],
      "host_key": saved["host_key"],
      "scope": saved.get("scope", ""),
      "oauth_path": saved["oauth_path"],
  }


def refresh_onshape_oauth_token(
    *,
    base_url: str = "",
    refresh_token: str = "",
    client_id: str = "",
    client_secret: str = "",
    token_url: str = "",
    oauth_path: str = "",
    app_config_path: str = "",
    allow_public_onshape: bool = False,
    _allow_loopback_for_testing: bool = False,
    _resolve_host_fn: Callable[[str, int], list[str]] | None = None,
) -> dict[str, Any]:
  """Refreshes an Onshape OAuth2 token and atomically persists rotated tokens.

  Args:
    base_url: Target Onshape Enterprise base URL.
    refresh_token: Optional explicit refresh token (loads from store if empty).
    client_id: Optional OAuth2 client ID override.
    client_secret: Optional OAuth2 client secret override.
    token_url: Optional OAuth2 token endpoint URL override.
    oauth_path: Optional explicit `onshape_oauth.json` path.
    app_config_path: Optional explicit `onshape_oauth_app.json` path.
    allow_public_onshape: Must stay False for Google business data.
    _allow_loopback_for_testing: Internal test-only loopback opt-in.
    _resolve_host_fn: Optional internal DNS resolver override for tests.

  Returns:
    Updated token dict including `access_token`, `refresh_token`, `expires_at`,
    `expires_in_s`, `base_url`, `host_key`, `oauth_path`, and `rotated`.

  Raises:
    ValueError: If no refresh token is available.
    OnshapeApiError: If host policy is violated or refresh request fails.
  """
  stored_entry, stored_base, _ = load_onshape_oauth_token(
      base_url=base_url,
      oauth_path=oauth_path,
      match_exact_host=bool((base_url or "").strip()),
  )
  eff_refresh = (refresh_token or "").strip() or str(
      (stored_entry or {}).get("refresh_token") or ""
  ).strip()
  if not eff_refresh:
    raise ValueError(
        "No Onshape OAuth2 refresh_token available; re-authenticate via "
        "onshape_entitlement_audit(action='oauth_start')."
    )
  eff_base = (
      (base_url or "").strip() or stored_base or get_default_base_url()
  ).rstrip("/")
  _check_onshape_host_policy(
      eff_base,
      allow_public_onshape=allow_public_onshape,
      allow_loopback=_allow_loopback_for_testing,
      require_base_only=True,
  )

  app_cfg = load_onshape_oauth_app_config(
      client_id=client_id or str((stored_entry or {}).get("client_id") or ""),
      client_secret=client_secret,
      token_url=token_url or str((stored_entry or {}).get("token_url") or ""),
      app_config_path=app_config_path,
  )
  _, eff_token_url = _resolve_oauth_endpoints(
      eff_base, app_cfg, allow_loopback=_allow_loopback_for_testing
  )

  form: dict[str, str] = {
      "grant_type": "refresh_token",
      "refresh_token": eff_refresh,
  }
  if app_cfg["client_id"]:
    form["client_id"] = app_cfg["client_id"]
  if app_cfg["client_secret"]:
    form["client_secret"] = app_cfg["client_secret"]

  token_resp = _post_oauth_token_form(
      eff_token_url,
      form,
      allow_public_onshape=allow_public_onshape,
      allow_loopback=_allow_loopback_for_testing,
      resolve_host_fn=_resolve_host_fn,
  )
  new_refresh = (
      str(token_resp.get("refresh_token") or "").strip() or eff_refresh
  )
  raw_expires = token_resp.get("expires_in")
  try:
    expires_in = float(raw_expires) if raw_expires is not None else 3600.0
  except (TypeError, ValueError):
    expires_in = 3600.0

  saved = save_onshape_oauth_token(
      base_url=eff_base,
      access_token=str(token_resp["access_token"]),
      refresh_token=new_refresh,
      expires_in=expires_in,
      token_type=str(token_resp.get("token_type") or "Bearer"),
      scope=str(
          token_resp.get("scope")
          or (stored_entry or {}).get("scope")
          or app_cfg["scope"]
      ),
      token_url=eff_token_url,
      client_id=app_cfg["client_id"],
      oauth_path=oauth_path,
  )
  expires_in_s = (
      int(round(float(saved["expires_at"]) - time.time()))
      if float(saved.get("expires_at") or 0.0) > 0.0
      else None
  )
  return {
      **saved,
      "expires_in_s": expires_in_s,
      "rotated": new_refresh != eff_refresh,
  }


class OnshapeRestClient:
  """Pure-stdlib Onshape REST client with HMAC/OAuth2 Bearer & 307 re-sign."""

  def __init__(
      self,
      *,
      access_key: str = "",
      secret_key: str = "",
      base_url: str = "",
      allow_public_onshape: bool = False,
      auth_mode: str = "",
      oauth_access_token: str = "",
      oauth_refresh_token: str = "",
      oauth_expires_at: float = 0.0,
      oauth_client_id: str = "",
      oauth_client_secret: str = "",
      oauth_token_url: str = "",
      oauth_path: str = "",
      oauth_pre_expiry_skew_s: float = ONSHAPE_OAUTH_PRE_EXPIRY_SKEW_S,
      resolve_host_fn: Callable[[str, int], list[str]] | None = None,
      opener: Any = None,
      _allow_loopback_for_testing: bool = False,
  ) -> None:
    resolved_mode = (auth_mode or "").strip().lower()
    if not resolved_mode:
      if (access_key or "").strip() or (secret_key or "").strip():
        resolved_mode = "hmac"
      elif (oauth_access_token or "").strip() or (
          oauth_refresh_token or ""
      ).strip():
        resolved_mode = "oauth2"
      else:
        resolved_mode = "hmac"

    self.auth_mode = resolved_mode
    self.access_key = ""
    self.secret_key = ""
    self._oauth_access_token = ""
    self._oauth_refresh_token = ""
    self._oauth_expires_at = float(oauth_expires_at or 0.0)
    self._oauth_client_id = (oauth_client_id or "").strip()
    self._oauth_client_secret = (oauth_client_secret or "").strip()
    self._oauth_token_url = (oauth_token_url or "").strip()
    self._oauth_path = (oauth_path or "").strip()
    self._oauth_pre_expiry_skew_s = max(0.0, float(oauth_pre_expiry_skew_s))

    if self.auth_mode == "oauth2":
      if (oauth_access_token or "").strip():
        self._oauth_access_token = _validate_oauth_bearer_token(
            oauth_access_token, label="access_token"
        )
      if (oauth_refresh_token or "").strip():
        self._oauth_refresh_token = _validate_oauth_bearer_token(
            oauth_refresh_token, label="refresh_token"
        )
      if not self._oauth_access_token and not self._oauth_refresh_token:
        raise ValueError(
            "Missing Onshape OAuth2 credentials (`oauth_access_token` or "
            "`oauth_refresh_token`)."
        )
    elif self.auth_mode == "hmac":
      self.access_key, self.secret_key = validate_api_tokens(
          access_key, secret_key
      )
    else:
      raise ValueError(
          f"Unsupported Onshape auth_mode {auth_mode!r}. Expected 'hmac' or "
          "'oauth2'."
      )

    self.base_url = (base_url or get_default_base_url()).strip().rstrip("/")
    self.allow_public_onshape = bool(allow_public_onshape)
    self.api_call_count = 0
    self._lock = threading.Lock()
    self._refresh_lock = threading.Lock()
    self._resolve_host_fn = resolve_host_fn
    self._allow_loopback_for_testing = bool(_allow_loopback_for_testing)
    self._check_host_policy(self.base_url, require_base_only=True)
    self._opener = (
        opener if opener is not None else _build_pinned_onshape_opener()
    )

  def _active_secrets(
      self, extra_secrets: Sequence[str] = ()
  ) -> tuple[str, ...]:
    """Returns non-empty active credentials for output and error redaction."""
    return tuple(
        dict.fromkeys(
            tok
            for item in (
                self.access_key,
                self.secret_key,
                self._oauth_access_token,
                self._oauth_refresh_token,
                self._oauth_client_secret,
                *extra_secrets,
            )
            if (tok := str(item or "").strip())
        )
    )

  @property
  def oauth_expires_at(self) -> float:
    """Epoch timestamp when the active OAuth2 access token expires."""
    return self._oauth_expires_at

  @property
  def oauth_expires_in_s(self) -> int | None:
    """Seconds until OAuth2 token expiry, or None when unknown/HMAC."""
    if self.auth_mode != "oauth2" or self._oauth_expires_at <= 0.0:
      return None
    return int(round(self._oauth_expires_at - time.time()))

  def _check_host_policy(
      self, url_or_base: str, *, require_base_only: bool = False
  ) -> None:
    _check_onshape_host_policy(
        url_or_base,
        allow_public_onshape=self.allow_public_onshape,
        allow_loopback=self._allow_loopback_for_testing,
        require_base_only=require_base_only,
    )

  def _maybe_refresh_oauth_token(
      self, *, force: bool = False, failed_token: str = ""
  ) -> bool:
    """Refreshes the OAuth2 access token if expired/near-expiry or forced."""
    if self.auth_mode != "oauth2" or not self._oauth_refresh_token:
      return False
    with self._refresh_lock:
      if (
          force
          and failed_token
          and self._oauth_access_token
          and self._oauth_access_token != failed_token
      ):
        return True
      now = time.time()
      needs_refresh = (
          force
          or not self._oauth_access_token
          or (
              self._oauth_expires_at > 0.0
              and now >= (
                  self._oauth_expires_at - self._oauth_pre_expiry_skew_s
              )
          )
      )
      if not needs_refresh:
        return False
      refreshed = refresh_onshape_oauth_token(
          base_url=self.base_url,
          refresh_token=self._oauth_refresh_token,
          client_id=self._oauth_client_id,
          client_secret=self._oauth_client_secret,
          token_url=self._oauth_token_url,
          oauth_path=self._oauth_path,
          allow_public_onshape=self.allow_public_onshape,
          _allow_loopback_for_testing=self._allow_loopback_for_testing,
          _resolve_host_fn=self._resolve_host_fn,
      )
      self._oauth_access_token = str(refreshed["access_token"])
      if refreshed.get("refresh_token"):
        self._oauth_refresh_token = str(refreshed["refresh_token"])
      self._oauth_expires_at = float(refreshed.get("expires_at") or 0.0)
      return True

  @staticmethod
  def _make_nonce(length: int = 25) -> str:
    alphabet = string.ascii_lowercase + string.ascii_uppercase + string.digits
    return "".join(random.choice(alphabet) for _ in range(length))

  def make_auth_headers(
      self,
      method: str,
      path: str,
      query_params: Mapping[str, Any] | str | None = None,
      content_type: str = "application/json",
      accept: str = "application/vnd.onshape.v2+json;charset=UTF-8;qs=0.2",
  ) -> dict[str, str]:
    """Builds Onshape HMAC-SHA256 or OAuth2 Bearer authentication headers."""
    if self.auth_mode == "oauth2":
      return {
          "Content-Type": content_type,
          "Authorization": f"Bearer {self._oauth_access_token}",
          "User-Agent": "GemCAD-OnshapeAdapter/1.0",
          "Accept": accept,
      }

    method_upper = method.upper()
    date_str = email_utils.format_datetime(
        datetime.datetime.now(datetime.timezone.utc), usegmt=True
    )
    nonce = self._make_nonce()

    if isinstance(query_params, str):
      query_str = query_params
    elif query_params:
      query_str = urllib.parse.urlencode(query_params)
    else:
      query_str = ""

    hmac_str = (
        f"{method_upper}\n{nonce}\n{date_str}\n{content_type}\n"
        f"{path}\n{query_str}\n"
    ).lower()
    signature = base64.b64encode(
        hmac.new(
            self.secret_key.encode("utf-8"),
            hmac_str.encode("utf-8"),
            digestmod=hashlib.sha256,
        ).digest()
    ).decode("utf-8")

    return {
        "Content-Type": content_type,
        "Date": date_str,
        "On-Nonce": nonce,
        "Authorization": f"On {self.access_key}:HmacSHA256:{signature}",
        "User-Agent": "GemCAD-OnshapeAdapter/1.0",
        "Accept": accept,
    }

  def _send_once(
      self,
      method: str,
      url: str,
      headers: Mapping[str, str],
      data: bytes | None,
      timeout: float,
  ) -> tuple[int, dict[str, str], bytes]:
    secrets_to_redact = self._active_secrets([
        v
        for k, v in headers.items()
        if k.lower() in ("authorization", "cookie") and v
    ])

    def _bump_count() -> None:
      with self._lock:
        self.api_call_count += 1

    return _open_pinned_http(
        method,
        url,
        headers=headers,
        data=data,
        timeout=timeout,
        opener=self._opener,
        allow_loopback=self._allow_loopback_for_testing,
        resolve_host_fn=self._resolve_host_fn,
        secrets_to_redact=secrets_to_redact,
        on_before_open=_bump_count,
    )

  def _execute_with_redirects(
      self,
      *,
      method: str,
      url: str,
      content_type: str,
      accept: str,
      extra_headers: Mapping[str, str],
      data: bytes | None,
      timeout: float,
      allow_download_redirect: bool = False,
  ) -> tuple[int, dict[str, str], bytes]:
    """Sends one authenticated request and validates up to 3 redirect hops."""
    current_url, current_method, current_data = url, method.upper(), data
    current_content_type, current_extra = content_type, dict(extra_headers)
    try:
      split_initial = urllib.parse.urlsplit(current_url)
    except ValueError as exc:
      raise OnshapeApiError(
          f"Invalid Onshape request URL: {_strip_url_query(current_url)!r}",
          error_code="onshape_invalid_url",
      ) from exc
    req_headers = self.make_auth_headers(
        current_method,
        split_initial.path or "/",
        split_initial.query,
        content_type=current_content_type,
        accept=accept,
    )
    req_headers.update(current_extra)
    status, resp_headers, resp_bytes = self._send_once(
        current_method, current_url, req_headers, current_data, timeout
    )

    redirects = 0
    left_onshape_origin = False
    while status in (301, 302, 303, 307, 308) and redirects < 3:
      raw_location = resp_headers.get("location", "")
      if _has_control_chars(raw_location):
        raise OnshapeApiError(
            "Blocked Onshape redirect containing control characters.",
            error_code="onshape_redirect_blocked",
        )
      location = raw_location.strip()
      if not location:
        break
      try:
        next_url = urllib.parse.urljoin(current_url, location)
        split_next = urllib.parse.urlsplit(next_url)
      except ValueError as exc:
        raise OnshapeApiError(
            "Blocked malformed Onshape redirect URL.",
            error_code="onshape_redirect_blocked",
        ) from exc

      # RFC 9110: 303 -> GET (preserve HEAD); 301/302 POST -> GET; 307/308 keep.
      if status == 303:
        redir_method = "HEAD" if current_method == "HEAD" else "GET"
        redir_data = None
      elif status in (301, 302) and current_method == "POST":
        redir_method, redir_data = "GET", None
      else:
        redir_method, redir_data = current_method, current_data

      is_onshape_target = _check_onshape_host_policy(
          next_url,
          allow_public_onshape=self.allow_public_onshape,
          allow_loopback=self._allow_loopback_for_testing,
          allow_download_hosts=(
              allow_download_redirect and redir_method in ("GET", "HEAD")
          ),
      )
      if not is_onshape_target:
        left_onshape_origin = True
      if left_onshape_origin:
        redir_data = None
      if redir_data is None and current_data is not None:
        current_extra = {
            k: v
            for k, v in current_extra.items()
            if k.lower() != "content-length"
        }
        if current_content_type.lower().startswith("multipart/"):
          current_content_type = "application/json"

      if is_onshape_target and not left_onshape_origin:
        redir_headers = self.make_auth_headers(
            redir_method,
            split_next.path or "/",
            split_next.query,
            content_type=current_content_type,
            accept=accept,
        )
        redir_headers.update(current_extra)
      else:
        redir_headers = {"Accept": accept, "User-Agent": "GemCAD-Onshape/1.0"}
      status, resp_headers, resp_bytes = self._send_once(
          redir_method, next_url, redir_headers, redir_data, timeout
      )
      current_url, current_method, current_data = (
          next_url,
          redir_method,
          redir_data,
      )
      redirects += 1
    return status, resp_headers, resp_bytes

  def request(
      self,
      method: str,
      path: str,
      *,
      query_params: Mapping[str, Any] | None = None,
      body: Any = None,
      headers: Mapping[str, str] | None = None,
      timeout: float = 60.0,
      base_url_override: str = "",
      allow_download_redirect: bool = False,
  ) -> Any:
    """Executes an authenticated Onshape REST request with 307 & 401 refresh."""
    eff_base = (base_url_override or self.base_url).strip().rstrip("/")
    self._check_host_policy(eff_base, require_base_only=True)
    raw_path = str(path or "")
    clean_path = raw_path.strip()
    if (
        _has_control_chars(raw_path)
        or not clean_path
        or "://" in clean_path
        or clean_path.startswith("//")
        or "\\" in clean_path
        or "#" in clean_path
        or any(ch.isspace() for ch in clean_path)
    ):
      raise OnshapeApiError(
          "Invalid Onshape API path: must be a relative path without control"
          " chars, scheme, host override, fragment, whitespace, or backslash.",
          error_code="onshape_invalid_path",
      )
    if not clean_path.startswith("/"):
      clean_path = "/" + clean_path
    try:
      split_path = urllib.parse.urlsplit(clean_path)
    except ValueError as exc:
      raise OnshapeApiError(
          "Invalid Onshape API path syntax.", error_code="onshape_invalid_path"
      ) from exc
    path = split_path.path or "/"
    combined_query = split_path.query
    if query_params and (encoded_q := urllib.parse.urlencode(query_params)):
      combined_query = (
          f"{combined_query}&{encoded_q}" if combined_query else encoded_q
      )

    url = eff_base + path + (f"?{combined_query}" if combined_query else "")
    self._check_host_policy(url)

    content_type = "application/json"
    accept = "application/vnd.onshape.v2+json;charset=UTF-8;qs=0.2"
    extra_headers: dict[str, str] = {}
    extra_header_secrets: list[str] = []
    for key, val in (headers or {}).items():
      low_key = key.lower()
      if low_key == "content-type":
        content_type = val
      elif low_key == "accept":
        accept = val
      else:
        extra_headers[key] = val
        if low_key in ("authorization", "cookie") and val:
          extra_header_secrets.append(val)

    data: bytes | None = None
    if body is not None:
      if isinstance(body, (bytes, bytearray)):
        data = bytes(body)
      elif "json" in content_type.lower() and not isinstance(body, str):
        data = json.dumps(body).encode("utf-8")
      else:
        data = (body if isinstance(body, str) else str(body)).encode("utf-8")

    if self.auth_mode == "oauth2":
      self._maybe_refresh_oauth_token(force=False)

    token_before, refresh_before = (
        self._oauth_access_token,
        self._oauth_refresh_token,
    )
    status, resp_headers, resp_bytes = self._execute_with_redirects(
        method=method,
        url=url,
        content_type=content_type,
        accept=accept,
        extra_headers=extra_headers,
        data=data,
        timeout=timeout,
        allow_download_redirect=allow_download_redirect,
    )

    if (
        status == 401
        and self.auth_mode == "oauth2"
        and self._oauth_refresh_token
        and self._maybe_refresh_oauth_token(
            force=True, failed_token=token_before
        )
    ):
      status, resp_headers, resp_bytes = self._execute_with_redirects(
          method=method,
          url=url,
          content_type=content_type,
          accept=accept,
          extra_headers=extra_headers,
          data=data,
          timeout=timeout,
          allow_download_redirect=allow_download_redirect,
      )

    active_secrets = self._active_secrets(
        (*extra_header_secrets, token_before, refresh_before)
    )
    if status < 200 or status >= 300:
      full_err_text = _scrub_error_text(
          resp_bytes.decode("utf-8", errors="replace"), active_secrets
      )
      err_text = full_err_text[:1200]
      details = _redact_payload(
          parse_onshape_api_error_body(full_err_text, status_code=status),
          active_secrets,
      )
      hint = ""
      if (
          status == 403
          and method.upper() == "DELETE"
          and "/elements" in path.lower()
      ):
        hint = " " + _delete_element_403_remediation(path)
      err_msg = _scrub_error_text(
          _format_onshape_api_error(
              method, _strip_url_query(path), status, err_text, details, hint
          ),
          active_secrets,
      )
      raise OnshapeApiError(
          err_msg,
          status_code=status,
          body=err_text,
          needs_setup=(status == 401),
          remediation=(get_credentials_remediation() if status == 401 else ""),
          api_error_details=details,
      )

    ctype_low = resp_headers.get("content-type", "").lower()
    if "json" in ctype_low or "vnd.onshape" in ctype_low:
      text = resp_bytes.decode("utf-8", errors="replace").strip()
      return _redact_payload(json.loads(text) if text else {}, active_secrets)
    if not resp_bytes and (
        "application/json" in accept.lower() or "vnd.onshape" in accept.lower()
    ):
      return {}
    if (
        (
            ctype_low.startswith("text/")
            or "xml" in ctype_low
            or "javascript" in ctype_low
        )
        and resp_bytes
        and active_secrets
    ):
      return _redact_bytes(resp_bytes, active_secrets)
    return resp_bytes

  def upload_blob_element(
      self,
      did: str,
      wid: str,
      file_path: str,
      *,
      translate: bool = True,
      flatten_assemblies: bool = True,
      create_composite: bool = False,
      allow_faulty_parts: bool = True,
      y_axis_is_up: bool = True,
      base_url_override: str = "",
  ) -> Any:
    """Uploads a local CAD file via multipart HMAC `/api/v6/blobelements`."""
    abs_file = _validate_onshape_import_path(file_path)
    _preflight_onshape_import_file(
        abs_file, max_bytes=_ONSHAPE_IMPORT_MAX_BYTES
    )
    file_bytes = _read_file_bytes_nofollow(
        abs_file, max_bytes=_ONSHAPE_IMPORT_MAX_BYTES
    )
    path = f"/api/v6/blobelements/d/{did}/w/{wid}"
    filename = (
        os.path.basename(abs_file)
        .replace('"', "_")
        .replace("\r", "")
        .replace("\n", "")
    )
    boundary = f"----GemCadOnshapeBoundary{self._make_nonce(18)}"
    content_type = f"multipart/form-data; boundary={boundary}"
    fields = {
        "translate": str(translate).lower(),
        "flattenAssemblies": str(flatten_assemblies).lower(),
        "createComposite": str(create_composite).lower(),
        "allowFaultyParts": str(allow_faulty_parts).lower(),
        "yAxisIsUp": str(y_axis_is_up).lower(),
        "encodedFilename": urllib.parse.quote(filename),
    }
    parts: list[bytes] = []
    for key, val in fields.items():
      parts.append(
          (
              f"--{boundary}\r\n"
              f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
              f"{val}\r\n"
          ).encode("utf-8")
      )
    parts.append(
        (
            f"--{boundary}\r\n"
            'Content-Disposition: form-data; name="file";'
            f' filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
    )
    parts.append(file_bytes)
    parts.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    payload = b"".join(parts)
    return self.request(
        "POST",
        path,
        body=payload,
        headers={"Content-Type": content_type},
        timeout=120.0,
        base_url_override=base_url_override,
    )


# ---------------------------------------------------------------------------
# Local File I/O Validation & Symlink-Safe Helpers
# ---------------------------------------------------------------------------

_ONSHAPE_IMPORT_ALLOWED_EXTENSIONS: frozenset[str] = frozenset({
    ".step",
    ".stp",
    ".stl",
    ".obj",
    ".3mf",
    ".x_t",
    ".x_b",
    ".igs",
    ".iges",
    ".sat",
    ".sldprt",
    ".sldasm",
    ".prt",
    ".asm",
    ".catpart",
    ".catproduct",
    ".ipt",
    ".iam",
    ".dxf",
    ".dwg",
    ".3dm",
    ".glb",
    ".gltf",
    ".jt",
    ".f3d",
    ".fcstd",
    ".zip",
})
_ONSHAPE_IMPORT_MAX_BYTES = 250 * 1024 * 1024  # 250 MiB
_ONSHAPE_VIEW_PREFIX_RE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_ONSHAPE_EXPORT_ALLOWED_EXTENSIONS: Mapping[str, frozenset[str]] = (
    py_types.MappingProxyType({
        "STEP": frozenset({".step", ".stp"}),
        "STL": frozenset({".stl"}),
        "PARASOLID": frozenset({".x_t", ".x_b"}),
        "GLTF": frozenset({".glb", ".gltf"}),
    })
)
_ONSHAPE_DRAWING_PDF_EXTENSIONS: frozenset[str] = frozenset({".pdf"})
_SENSITIVE_HOME_RELDIRS: tuple[tuple[str, ...], ...] = (
    (".ssh",),
    (".aws",),
    (".gnupg",),
    (".config", "gcloud"),
    (".kube",),
    (".config", "gemcad", "secrets"),
    (".local", "share", "gemcad", "secrets"),
)
_PLUGIN_DATA_SECRET_SUBDIRS: tuple[str, ...] = (
    "secrets",
    "vault",
    "credentials",
    "oauth",
)
_SENSITIVE_SYSTEM_WRITE_DIRS: tuple[str, ...] = (
    "/etc",
    "/private/etc",
    *(prefix.rstrip("/") for prefix in _CITC_PREFIXES),
)


def _norm_compare_path(path: str) -> str:
  """Normalizes a path for containment/equality comparisons across OSes."""
  normed = os.path.normcase(os.path.normpath(path))
  if sys.platform == "win32":
    if normed.startswith("\\\\?\\unc\\"):
      normed = "\\\\" + normed[len("\\\\?\\unc\\") :]
    elif normed.startswith(("\\\\?\\", "\\\\.\\")):
      normed = normed[4:]
    return os.path.normcase(os.path.normpath(normed))
  if sys.platform == "darwin":
    return normed.lower()
  return normed


def _is_path_within(candidate: str, root: str) -> bool:
  """Returns True when `candidate` is equal to or inside `root`."""
  norm_candidate = _norm_compare_path(candidate)
  norm_root = _norm_compare_path(root)
  try:
    return os.path.commonpath([norm_candidate, norm_root]) == norm_root
  except ValueError:
    return False


def _blocked_sensitive_dirs(*, include_system_write_dirs: bool) -> list[str]:
  """Returns normalized sensitive directories blocked for Onshape file I/O."""
  blocked: list[str] = []
  home_dir = os.path.abspath(os.path.expanduser("~"))
  for parts in _SENSITIVE_HOME_RELDIRS:
    blocked.append(os.path.join(home_dir, *parts))

  plugin_data_roots: list[str] = []
  if secret_store is not None:
    try:
      plugin_data_roots.append(str(secret_store.resolve_data_dir()))
    except (secret_store.SecretStoreError, OSError, ValueError):
      pass
  resolved_data_dir = _resolve_plugin_data_dir()
  if resolved_data_dir is not None:
    plugin_data_roots.append(str(resolved_data_dir))
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw_dir = os.environ.get(env_key, "").strip()
    if raw_dir:
      plugin_data_roots.append(os.path.abspath(os.path.expanduser(raw_dir)))
  xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
  if xdg_data_home:
    plugin_data_roots.append(
        os.path.join(
            os.path.abspath(os.path.expanduser(xdg_data_home)), "gemcad"
        )
    )
  local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
  if local_app_data:
    plugin_data_roots.append(
        os.path.join(
            os.path.abspath(os.path.expanduser(local_app_data)), "GemCAD"
        )
    )
  plugin_data_roots.extend((
      os.path.join(home_dir, ".config", "gemcad"),
      os.path.join(home_dir, ".local", "share", "gemcad"),
      os.path.join(home_dir, "Library", "Application Support", "GemCAD"),
  ))
  for root in dict.fromkeys(plugin_data_roots):
    for subdir in _PLUGIN_DATA_SECRET_SUBDIRS:
      blocked.append(os.path.join(root, subdir))

  if include_system_write_dirs:
    for sys_dir in _SENSITIVE_SYSTEM_WRITE_DIRS:
      blocked.append(os.path.abspath(sys_dir))
  return blocked


def _check_not_in_sensitive_dir(
    abs_path: str, *, include_system_write_dirs: bool, label: str
) -> None:
  """Rejects paths inside blocked credential, system, or CitC directories."""
  resolved_path = os.path.realpath(abs_path)
  for blocked in _blocked_sensitive_dirs(
      include_system_write_dirs=include_system_write_dirs
  ):
    blocked_abs = os.path.abspath(blocked)
    blocked_real = os.path.realpath(blocked_abs)
    for candidate in (abs_path, resolved_path):
      for root in (blocked_abs, blocked_real):
        if _is_path_within(candidate, root):
          raise ValueError(
              f"Refusing to access {label} inside blocked directory: {abs_path}"
          )


def _validate_onshape_import_path(file_path: str) -> str:
  """Validates a local CAD file path before uploading to Onshape."""
  if not isinstance(file_path, str) or not file_path.strip():
    raise ValueError("`file_path` must be a non-empty local CAD file path.")
  if "\x00" in file_path:
    raise ValueError("`file_path` must not contain null bytes.")
  abs_file = os.path.abspath(os.path.expanduser(file_path.strip()))
  if os.path.islink(abs_file):
    raise ValueError(f"Refusing to upload symlink: {abs_file}")
  _check_not_in_sensitive_dir(
      abs_file, include_system_write_dirs=False, label="CAD upload file"
  )
  ext = os.path.splitext(abs_file)[1].lower()
  if ext not in _ONSHAPE_IMPORT_ALLOWED_EXTENSIONS:
    allowed = ", ".join(sorted(_ONSHAPE_IMPORT_ALLOWED_EXTENSIONS))
    raise ValueError(
        f"Unsupported CAD import extension {ext!r} for {abs_file}. "
        f"Allowed extensions: {allowed}"
    )
  return abs_file


def _preflight_onshape_import_file(
    abs_file: str, *, max_bytes: int = _ONSHAPE_IMPORT_MAX_BYTES
) -> None:
  """Checks existence, non-symlink regular file status, and size cap."""
  try:
    st = os.lstat(abs_file)
  except FileNotFoundError as err:
    raise FileNotFoundError(f"CAD file not found: {abs_file}") from err
  if stat.S_ISLNK(st.st_mode):
    raise ValueError(f"Refusing to upload symlink: {abs_file}")
  if not stat.S_ISREG(st.st_mode):
    raise ValueError(f"Refusing to upload non-regular file: {abs_file}")
  if st.st_size > max_bytes:
    raise ValueError(
        f"CAD file exceeds maximum upload size ({max_bytes} bytes): "
        f"{abs_file} ({st.st_size} bytes)"
    )


def _read_file_bytes_nofollow(
    abs_file: str, *, max_bytes: int = _ONSHAPE_IMPORT_MAX_BYTES
) -> bytes:
  """Reads a regular local file without following symlinks, enforcing size."""
  if os.path.islink(abs_file):
    raise ValueError(f"Refusing to upload symlink: {abs_file}")
  flags = (
      os.O_RDONLY
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_NONBLOCK", 0)
      | getattr(os, "O_BINARY", 0)
  )
  try:
    fd = os.open(abs_file, flags)
  except FileNotFoundError as err:
    raise FileNotFoundError(f"CAD file not found: {abs_file}") from err
  except OSError as err:
    if err.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
      raise ValueError(f"Refusing to upload symlink: {abs_file}") from err
    raise
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      raise ValueError(f"Refusing to upload non-regular file: {abs_file}")
    if st.st_size > max_bytes:
      raise ValueError(
          f"CAD file exceeds maximum upload size ({max_bytes} bytes): "
          f"{abs_file} ({st.st_size} bytes)"
      )
  except BaseException:
    os.close(fd)
    raise
  with os.fdopen(fd, "rb") as handle:
    payload = handle.read(max_bytes + 1)
  if len(payload) > max_bytes:
    raise ValueError(
        f"CAD file exceeds maximum upload size ({max_bytes} bytes): {abs_file}"
    )
  return payload


def _validate_onshape_view_prefix(prefix: str) -> str:
  """Validates shaded-view filename prefix against strict slug rules."""
  if not isinstance(prefix, str):
    raise ValueError("`prefix` must be a string.")
  if (
      not prefix
      or ".." in prefix
      or "/" in prefix
      or "\\" in prefix
      or not _ONSHAPE_VIEW_PREFIX_RE.match(prefix)
  ):
    raise ValueError(
        f"Invalid shaded-view prefix {prefix!r}: must match "
        r"\A[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z without '..', '/', or '\\'."
    )
  return prefix


def _validate_onshape_output_dir(raw_dir: str) -> str:
  """Validates a local output directory for Onshape artifacts."""
  if not isinstance(raw_dir, str) or not raw_dir.strip():
    raise ValueError("Output directory must be non-empty.")
  if "\x00" in raw_dir:
    raise ValueError("Output directory must not contain null bytes.")
  abs_dir = os.path.abspath(os.path.expanduser(raw_dir.strip()))
  _check_not_in_sensitive_dir(
      abs_dir, include_system_write_dirs=True, label="output directory"
  )
  return abs_dir


def _reject_existing_non_regular_dest(abs_dest: str) -> None:
  """Rejects pre-existing symlinks or non-regular files at write targets."""
  try:
    st = os.lstat(abs_dest)
  except FileNotFoundError:
    return
  if stat.S_ISLNK(st.st_mode):
    raise ValueError(f"Refusing to overwrite symlink destination: {abs_dest}")
  if not stat.S_ISREG(st.st_mode):
    raise ValueError(
        f"Refusing to write to non-regular destination: {abs_dest}"
    )


def _validate_onshape_view_output_path(
    out_dir: str, prefix: str, view_name: str
) -> str:
  """Validates a shaded-view PNG path stays inside `out_dir` without symlinks."""
  out_path = os.path.abspath(os.path.join(out_dir, f"{prefix}_{view_name}.png"))
  _reject_existing_non_regular_dest(out_path)
  real_out_dir = os.path.realpath(out_dir)
  real_out_path = os.path.realpath(out_path)
  if not _is_path_within(real_out_path, real_out_dir) or _norm_compare_path(
      real_out_path
  ) == _norm_compare_path(real_out_dir):
    raise ValueError(
        f"Shaded-view output path escapes output directory: {out_path}"
    )
  _check_not_in_sensitive_dir(
      out_path, include_system_write_dirs=True, label="shaded-view output file"
  )
  return out_path


def _validate_onshape_export_path(
    raw_path: str,
    *,
    allowed_extensions: frozenset[str],
    format_label: str,
) -> str:
  """Validates an Onshape export destination path (extension, symlink, dir)."""
  if not isinstance(raw_path, str) or not raw_path.strip():
    raise ValueError("`output_path` must be a non-empty file path.")
  if "\x00" in raw_path:
    raise ValueError("`output_path` must not contain null bytes.")
  abs_dest = os.path.abspath(os.path.expanduser(raw_path.strip()))
  _reject_existing_non_regular_dest(abs_dest)
  _check_not_in_sensitive_dir(
      abs_dest, include_system_write_dirs=True, label=f"{format_label} export"
  )
  ext = os.path.splitext(abs_dest)[1].lower()
  if ext not in allowed_extensions:
    expected = ", ".join(sorted(allowed_extensions))
    raise ValueError(
        f"Invalid output extension {ext!r} for {format_label} export "
        f"({abs_dest}); expected one of: {expected}"
    )
  return abs_dest


def _safe_default_export_dest(
    scratch_dir: str,
    stem_prefix: str,
    raw_eid: str,
    ext: str,
    *,
    allowed_extensions: frozenset[str],
    format_label: str,
) -> str:
  """Builds and validates an auto-named export path inside `scratch_dir`."""
  abs_scratch = os.path.abspath(os.path.expanduser(scratch_dir))
  safe_eid = re.sub(r"[^A-Za-z0-9_-]", "_", str(raw_eid or "")).strip("_")[:8]
  if not safe_eid:
    safe_eid = "element"
  dest = _validate_onshape_export_path(
      os.path.join(abs_scratch, f"{stem_prefix}_{safe_eid}{ext}"),
      allowed_extensions=allowed_extensions,
      format_label=format_label,
  )
  real_scratch = os.path.realpath(abs_scratch)
  real_dest = os.path.realpath(dest)
  if not _is_path_within(real_dest, real_scratch) or _norm_compare_path(
      real_dest
  ) == _norm_compare_path(real_scratch):
    raise ValueError(
        f"Default {format_label} export path escapes scratch directory: {dest}"
    )
  return dest


def _write_file_bytes_nofollow(abs_dest: str, data: bytes) -> None:
  """Writes bytes to a regular file without following symlinks."""
  _reject_existing_non_regular_dest(abs_dest)
  flags = (
      os.O_WRONLY
      | os.O_CREAT
      | os.O_TRUNC
      | getattr(os, "O_NOFOLLOW", 0)
      | getattr(os, "O_NONBLOCK", 0)
      | getattr(os, "O_BINARY", 0)
  )
  try:
    fd = os.open(abs_dest, flags, 0o600)
  except OSError as err:
    if err.errno in (errno.ELOOP, getattr(errno, "EMLINK", -1)):
      raise ValueError(
          f"Refusing to overwrite symlink destination: {abs_dest}"
      ) from err
    if err.errno == errno.ENXIO:
      raise ValueError(
          f"Refusing to write to non-regular destination: {abs_dest}"
      ) from err
    raise
  try:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
      raise ValueError(
          f"Refusing to write to non-regular destination: {abs_dest}"
      )
  except BaseException:
    os.close(fd)
    raise
  with os.fdopen(fd, "wb") as handle:
    handle.write(data)


# ---------------------------------------------------------------------------
# Geometry, Transform, Material & Native Feature Helpers (FluentCAD parity)
# ---------------------------------------------------------------------------


def _delete_element_403_remediation(path: str = "") -> str:
  """Returns actionable remediation guidance for HTTP 403 on DELETE /elements."""
  del path
  return (
      "Remediation: (1) Remove individual features inside the tab via "
      "`onshape_create_native_features` with "
      '`{"type": "delete_feature", "feature_id": "..."}` instead of '
      "deleting the whole tab; (2) verify your Onshape API key includes the "
      "`OAuth2Delete` scope (regenerate at "
      "`https://<tenant>.onshape.com/user/developer/apiKeys` with Delete "
      "permission if needed); or (3) branch a `DEV` workspace via "
      '`onshape_create_or_open_document(action="branch_workspace", '
      'branch_name="DEV")`.'
  )


def _parse_rgb_color(raw_rgb: Any) -> tuple[int, int, int]:
  """Parses RGB color from JSON (including nested double-encoded strings).

  Accepts:
    - `[r, g, b]` or `(r, g, b)` (directly or JSON-encoded up to 3 levels)
    - `"r,g,b"` (or `"(r, g, b)"` / `"[r, g, b]"`)
    - `"#RRGGBB"` or `"#RGB"`
    - `{"red": r, "green": g, "blue": b}` or `{"r": r, "g": g, "b": b}`

  Args:
    raw_rgb: Raw RGB specification.

  Returns:
    Tuple `(red, green, blue)` with integer channels in `0..255`.

  Raises:
    ValueError: If `raw_rgb` cannot be parsed into 3 channels in `0..255`.
  """
  val: Any = raw_rgb
  for _ in range(3):
    if not isinstance(val, str):
      break
    stripped = val.strip()
    if not stripped:
      raise ValueError(
          "RGB color cannot be empty. Provide [r, g, b], (r, g, b), 'r,g,b', "
          "'#RRGGBB', or {'red': r, 'green': g, 'blue': b}."
      )
    try:
      decoded = json.loads(stripped)
    except ValueError:
      break
    if isinstance(decoded, (str, list, tuple, dict)):
      val = decoded
    else:
      break

  channels_raw: Sequence[Any] | None = None
  if isinstance(val, Mapping):
    lower_map = {str(k).strip().lower(): v for k, v in val.items()}
    r_val = lower_map.get("red", lower_map.get("r"))
    g_val = lower_map.get("green", lower_map.get("g"))
    b_val = lower_map.get("blue", lower_map.get("b"))
    if r_val is not None and g_val is not None and b_val is not None:
      channels_raw = (r_val, g_val, b_val)
  elif isinstance(val, (list, tuple)):
    channels_raw = val
  elif isinstance(val, str):
    txt = val.strip()
    if _HEX_RGB_RE.match(txt):
      hex_digits = txt[1:]
      if len(hex_digits) == 3:
        hex_digits = "".join(ch * 2 for ch in hex_digits)
      return (
          int(hex_digits[0:2], 16),
          int(hex_digits[2:4], 16),
          int(hex_digits[4:6], 16),
      )
    inner = txt
    if (inner.startswith("[") and inner.endswith("]")) or (
        inner.startswith("(") and inner.endswith(")")
    ):
      inner = inner[1:-1].strip()
    if "," in inner:
      parts = [p.strip() for p in inner.split(",")]
      channels_raw = parts

  if channels_raw is None or len(channels_raw) != 3:
    raise ValueError(
        f"Invalid RGB color {raw_rgb!r}. Expected [r, g, b], (r, g, b), "
        "'r,g,b', '#RRGGBB', or {'red': r, 'green': g, 'blue': b} with "
        "integers in 0..255."
    )

  parsed: list[int] = []
  for idx, ch in enumerate(channels_raw):
    if isinstance(ch, bool):
      raise ValueError(
          f"Invalid RGB channel {idx} ({ch!r}) in {raw_rgb!r}: boolean not "
          "allowed; expected integer 0..255."
      )
    try:
      if isinstance(ch, int):
        iv = ch
      elif isinstance(ch, float):
        if not math.isfinite(ch):
          raise ValueError("non-finite float")
        iv = int(round(ch))
      else:
        s_ch = str(ch).strip()
        f_ch = float(s_ch)
        if not math.isfinite(f_ch):
          raise ValueError("non-finite value")
        iv = int(round(f_ch))
    except (TypeError, ValueError) as err:
      raise ValueError(
          f"Invalid RGB channel {idx} ({ch!r}) in {raw_rgb!r}: expected "
          "integer 0..255."
      ) from err
    if iv < 0 or iv > 255:
      raise ValueError(
          f"RGB channel {idx} ({iv}) out of range 0..255 in {raw_rgb!r}."
      )
    parsed.append(iv)
  return (parsed[0], parsed[1], parsed[2])


def _first_present(spec: Mapping[str, Any], keys: Sequence[str]) -> Any:
  """Returns the first non-None, non-blank value among `keys` in `spec`."""
  for key in keys:
    val = spec.get(key)
    if val is None:
      continue
    if isinstance(val, str) and not val.strip():
      continue
    return val
  return None


def _normalize_length_expr(raw_val: Any, default: str = "10 mm") -> str:
  """Normalizes an Onshape length expression, auto-appending ` mm` to bare numbers."""
  if raw_val is None:
    return default
  if isinstance(raw_val, bool):
    raise ValueError(
        f"Invalid length expression {raw_val!r}: expected number or expression "
        "string (e.g. '12.5 mm', 12.5, or '#wall_t')."
    )
  if isinstance(raw_val, (int, float)):
    if not math.isfinite(float(raw_val)):
      raise ValueError(f"Non-finite length value: {raw_val!r}")
    return f"{float(raw_val):g} mm"
  txt = str(raw_val).strip()
  if not txt:
    return default
  if _BARE_NUMBER_RE.match(txt):
    return f"{txt} mm"
  return txt


def _parse_strict_bool(
    value: Any, label: str, *, default: bool = False
) -> bool:
  """Parses a JSON boolean or strict boolean string without bool('false') bugs."""
  if value is None:
    return default
  if isinstance(value, bool):
    return value
  if isinstance(value, str):
    norm = value.strip().lower()
    if norm in ("true", "1", "yes", "on"):
      return True
    if norm in ("false", "0", "no", "off", ""):
      return False
  raise ValueError(
      f"Invalid boolean for `{label}`: {value!r}; expected true/false."
  )


def _parse_strict_int(value: Any, label: str, *, default: int) -> int:
  """Parses an integer parameter, defaulting None and rejecting bools/garbage."""
  if value is None:
    return default
  if isinstance(value, bool):
    raise ValueError(
        f"Invalid integer for `{label}`: {value!r}; booleans are not allowed."
    )
  if isinstance(value, int):
    return value
  if isinstance(value, str):
    try:
      return int(value.strip())
    except ValueError as exc:
      raise ValueError(f"Invalid integer for `{label}`: {value!r}.") from exc
  raise ValueError(f"Invalid integer for `{label}`: {value!r}.")


def _build_insert_instance_body(
    item: Mapping[str, Any], default_did: str
) -> dict[str, Any]:
  """Builds and validates an Onshape `/instances` POST payload.

  Conforms strictly to Onshape `BTAssemblyInstanceDefinitionParams` (accepting
  both snake_case and camelCase keys). Standard Content fasteners/hardware are
  inserted by specifying `document_id`, `version_id`, `element_id`, `part_id`,
  and `configuration` (with `isWholePartStudio=False`).

  Args:
    item: Instance insertion dict.
    default_did: Fallback document ID when `document_id`/`documentId` omitted.

  Returns:
    Valid Onshape REST `/instances` request body dict.

  Raises:
    ValueError: If required identifiers are missing, unsupported fields are
      supplied, or flags are contradictory.
  """
  unsupported_sc_keys = [
      key
      for key in (
          "is_standard_content",
          "isStandardContent",
          "standard_content_parameters",
          "standardContentParameters",
          "standard_content_parameters_id",
          "standardContentParametersId",
      )
      if key in item and item[key] is not None
  ]
  if unsupported_sc_keys:
    raise ValueError(
        "Onshape `BTAssemblyInstanceDefinitionParams` does not accept"
        f" {unsupported_sc_keys!r}. Insert Standard Content parts by passing"
        " `document_id`, `version_id`, `element_id`, `part_id`, and"
        " `configuration`."
    )

  element_id = str(
      item.get("element_id") or item.get("elementId") or ""
  ).strip()
  if not element_id:
    raise ValueError("insert_instance requires `element_id` (or `elementId`).")
  document_id = str(
      item.get("document_id") or item.get("documentId") or default_did
  ).strip()
  part_id = str(item.get("part_id") or item.get("partId") or "").strip()
  version_id = str(
      item.get("version_id") or item.get("versionId") or ""
  ).strip()
  microversion_id = str(
      item.get("microversion_id") or item.get("microversionId") or ""
  ).strip()
  feature_id = str(
      item.get("feature_id") or item.get("featureId") or ""
  ).strip()
  part_number = str(
      item.get("part_number") or item.get("partNumber") or ""
  ).strip()
  revision = str(item.get("revision") or "").strip()
  has_is_asm = ("is_assembly" in item) or ("isAssembly" in item)
  is_asm = _parse_strict_bool(
      item["is_assembly"]
      if "is_assembly" in item
      else item.get("isAssembly", False),
      "is_assembly",
      default=False,
  )
  has_whole_ps = ("is_whole_part_studio" in item) or (
      "isWholePartStudio" in item
  )
  is_whole_ps = _parse_strict_bool(
      item["is_whole_part_studio"]
      if "is_whole_part_studio" in item
      else item.get("isWholePartStudio", False),
      "is_whole_part_studio",
      default=False,
  )

  if is_asm and is_whole_ps:
    raise ValueError(
        "insert_instance cannot set both `is_assembly=True` and "
        "`is_whole_part_studio=True`."
    )
  if part_id and (is_asm or is_whole_ps):
    raise ValueError(
        "insert_instance with `part_id` cannot also set `is_assembly=True` "
        "or `is_whole_part_studio=True`."
    )
  if not part_id and not is_asm and not is_whole_ps:
    if has_whole_ps and has_is_asm:
      raise ValueError(
          "insert_instance requires one of: `part_id` (single part or"
          " Standard Content part), `is_whole_part_studio=True` (all parts in"
          " Part Studio), or `is_assembly=True` (subassembly). Omit boolean"
          " flags to default to `is_whole_part_studio=True`."
      )
    is_whole_ps = True

  body: dict[str, Any] = {
      "documentId": document_id,
      "elementId": element_id,
      "isAssembly": is_asm,
      "isWholePartStudio": is_whole_ps,
  }
  if part_id:
    body["partId"] = part_id
  if version_id:
    body["versionId"] = version_id
  if microversion_id:
    body["microversionId"] = microversion_id
  if feature_id:
    body["featureId"] = feature_id
  if part_number:
    body["partNumber"] = part_number
  if revision:
    body["revision"] = revision
  if item.get("configuration"):
    body["configuration"] = str(item["configuration"])
  if "is_hidden" in item or "isHidden" in item:
    raw_hidden = item["is_hidden"] if "is_hidden" in item else item["isHidden"]
    if raw_hidden is not None:
      body["isHidden"] = _parse_strict_bool(raw_hidden, "is_hidden")
  if "is_suppressed" in item or "isSuppressed" in item:
    raw_supp = (
        item["is_suppressed"]
        if "is_suppressed" in item
        else item["isSuppressed"]
    )
    if raw_supp is not None:
      body["isSuppressed"] = _parse_strict_bool(raw_supp, "is_suppressed")
  return body


def _poll_translation_with_backoff(
    client: OnshapeRestClient,
    trans_id: str,
    initial_trans: Mapping[str, Any],
    *,
    base_url_override: str,
    poll_timeout_s: float,
) -> dict[str, Any]:
  """Polls an async Onshape translation using exponential backoff up to 5.0s."""
  trans: dict[str, Any] = dict(initial_trans)
  state = str(trans.get("requestState") or "ACTIVE")
  if float(poll_timeout_s) <= 0.0:
    return trans
  deadline = time.monotonic() + max(0.1, float(poll_timeout_s))
  poll_idx = 0
  while state == "ACTIVE":
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
      break
    delay = _TRANSLATION_POLL_BACKOFF_S[
        min(poll_idx, len(_TRANSLATION_POLL_BACKOFF_S) - 1)
    ]
    time.sleep(min(delay, remaining))
    poll_idx += 1
    polled = client.request(
        "GET",
        f"/api/v6/translations/{trans_id}",
        base_url_override=base_url_override,
    )
    trans = dict(polled) if isinstance(polled, Mapping) else {}
    state = str(trans.get("requestState") or "")
  return trans


def _standard_view_matrices() -> dict[str, str]:
  s2 = math.sqrt(2.0) / 2.0
  s3 = math.sqrt(3.0) / 3.0
  s6 = math.sqrt(6.0) / 6.0
  return {
      "iso": f"{-s2},{s2},0,0,{-s6},{-s6},{2 * s6},0,{s3},{s3},{s3},0",
      "front": "1,0,0,0,0,0,1,0,0,-1,0,0",
      "back": "-1,0,0,0,0,0,1,0,0,1,0,0",
      "right": "0,1,0,0,0,0,1,0,1,0,0,0",
      "left": "0,-1,0,0,0,0,1,0,-1,0,0,0",
      "top": "1,0,0,0,0,1,0,0,0,0,1,0",
      "bottom": "1,0,0,0,0,-1,0,0,0,0,-1,0",
  }


def create_transform_matrix(
    tx_mm: float = 0.0,
    ty_mm: float = 0.0,
    tz_mm: float = 0.0,
    rx_deg: float = 0.0,
    ry_deg: float = 0.0,
    rz_deg: float = 0.0,
) -> list[float]:
  """Builds a 16-element row-major 4x4 homogeneous transform matrix (meters)."""
  rx, ry, rz = math.radians(rx_deg), math.radians(ry_deg), math.radians(rz_deg)
  cx, sx = math.cos(rx), math.sin(rx)
  cy, sy = math.cos(ry), math.sin(ry)
  cz, sz = math.cos(rz), math.sin(rz)
  return [
      cz * cy,
      cz * sy * sx - sz * cx,
      cz * sy * cx + sz * sx,
      tx_mm * 0.001,
      sz * cy,
      sz * sy * sx + cz * cx,
      sz * sy * cx - cz * sx,
      ty_mm * 0.001,
      -sy,
      cy * sx,
      cy * cx,
      tz_mm * 0.001,
      0.0,
      0.0,
      0.0,
      1.0,
  ]


def _orthogonalize_rot3x3(rot: list[list[float]]) -> list[list[float]]:
  """Gram-Schmidt orthogonalizes a 3x3 rotation matrix to stay on SO(3)."""
  c0 = [rot[0][0], rot[1][0], rot[2][0]]
  n0 = math.sqrt(sum(v * v for v in c0)) or 1.0
  u0 = [v / n0 for v in c0]

  c1 = [rot[0][1], rot[1][1], rot[2][1]]
  dot01 = sum(a * b for a, b in zip(u0, c1))
  p1 = [c1[i] - dot01 * u0[i] for i in range(3)]
  n1 = math.sqrt(sum(v * v for v in p1)) or 1.0
  u1 = [v / n1 for v in p1]

  u2 = [
      u0[1] * u1[2] - u0[2] * u1[1],
      u0[2] * u1[0] - u0[0] * u1[2],
      u0[0] * u1[1] - u0[1] * u1[0],
  ]
  return [
      [u0[0], u1[0], u2[0]],
      [u0[1], u1[1], u2[1]],
      [u0[2], u1[2], u2[2]],
  ]


def invert_rigid_transform(mat16: Sequence[float]) -> list[float]:
  """Computes the exact rigid inverse of a 16-element row-major SE(3) matrix."""
  rot = _orthogonalize_rot3x3([
      [mat16[0], mat16[1], mat16[2]],
      [mat16[4], mat16[5], mat16[6]],
      [mat16[8], mat16[9], mat16[10]],
  ])
  t = [mat16[3], mat16[7], mat16[11]]
  rt = [[rot[j][i] for j in range(3)] for i in range(3)]
  it = [-sum(rt[i][j] * t[j] for j in range(3)) for i in range(3)]
  return [
      rt[0][0],
      rt[0][1],
      rt[0][2],
      it[0],
      rt[1][0],
      rt[1][1],
      rt[1][2],
      it[1],
      rt[2][0],
      rt[2][1],
      rt[2][2],
      it[2],
      0.0,
      0.0,
      0.0,
      1.0,
  ]


def matmul_4x4(a: Sequence[float], b: Sequence[float]) -> list[float]:
  """Multiplies two 16-element row-major 4x4 matrices."""
  out = [0.0] * 16
  for r in range(4):
    for c in range(4):
      out[r * 4 + c] = sum(a[r * 4 + k] * b[k * 4 + c] for k in range(4))
  return out


def decompose_transform_m_to_mm(mat16: Sequence[float]) -> dict[str, Any]:
  """Converts a 16-element Onshape transform (meters) to mm + XYZ Euler deg."""
  if not mat16 or len(mat16) != 16:
    return {
        "translation_mm": [0.0, 0.0, 0.0],
        "euler_xyz_deg": [0.0, 0.0, 0.0],
        "rotation_3x3": [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]],
    }
  rot = [
      [float(mat16[0]), float(mat16[1]), float(mat16[2])],
      [float(mat16[4]), float(mat16[5]), float(mat16[6])],
      [float(mat16[8]), float(mat16[9]), float(mat16[10])],
  ]
  sy = math.sqrt(rot[0][0] * rot[0][0] + rot[1][0] * rot[1][0])
  if sy >= 1e-6:
    rx = math.atan2(rot[2][1], rot[2][2])
    ry = math.atan2(-rot[2][0], sy)
    rz = math.atan2(rot[1][0], rot[0][0])
  else:
    rx = math.atan2(-rot[1][2], rot[1][1])
    ry = math.atan2(-rot[2][0], sy)
    rz = 0.0
  return {
      "translation_mm": [
          round(float(mat16[3]) * 1000.0, 4) + 0.0,
          round(float(mat16[7]) * 1000.0, 4) + 0.0,
          round(float(mat16[11]) * 1000.0, 4) + 0.0,
      ],
      "euler_xyz_deg": [
          round(math.degrees(rx), 4) + 0.0,
          round(math.degrees(ry), 4) + 0.0,
          round(math.degrees(rz), 4) + 0.0,
      ],
      "rotation_3x3": [[round(v, 6) + 0.0 for v in row] for row in rot],
  }


def classify_part_role(
    name: str, is_standard_content: bool, material_name: str
) -> str:
  """Classifies an Onshape part as CUSTOM_PART, STANDARD_FASTENER, or COTS."""
  if is_standard_content:
    return "STANDARD_FASTENER"
  lower = (name or "").strip().lower()
  if any(
      tok in lower
      for tok in ("screw", "bolt", "nut", "washer", "dowel pin", "parallel pin")
  ):
    return "STANDARD_FASTENER"
  if re.search(r"^prt-\d+", lower):
    return "CUSTOM_PART"
  if any(
      tok in lower
      for tok in ("bearing", "linear rail", "guide rail", "carriage", "xt30")
  ):
    return "COTS_HARDWARE"
  if material_name and material_name != "NONE":
    return "CUSTOM_PART"
  return "COTS_HARDWARE"


def parse_material_dict(mat: Mapping[str, Any] | None) -> dict[str, Any]:
  """Extracts engineering properties from an Onshape part material block."""
  if not mat or not isinstance(mat, Mapping):
    return {
        "assigned": False,
        "display_name": "NONE",
        "density_kg_m3": None,
        "youngs_modulus_gpa": None,
        "tensile_yield_mpa": None,
        "poissons_ratio": None,
    }
  raw_props: dict[str, float] = {}
  for prop in mat.get("properties") or ():
    if not isinstance(prop, Mapping):
      continue
    pname = str(prop.get("name") or "")
    pval = prop.get("value")
    if pname and pval is not None:
      try:
        raw_props[pname] = float(pval)
      except (TypeError, ValueError):
        pass
  return {
      "assigned": True,
      "display_name": str(mat.get("displayName") or "Custom"),
      "library_name": str(mat.get("libraryName") or ""),
      "density_kg_m3": raw_props.get("DENS"),
      "youngs_modulus_gpa": (
          round(raw_props["YM"] * 1e-9, 4) if "YM" in raw_props else None
      ),
      "tensile_yield_mpa": (
          round(raw_props["YLD"] * 1e-6, 4) if "YLD" in raw_props else None
      ),
      "poissons_ratio": raw_props.get("PR"),
  }


def _q_default_plane(plane_name: str) -> dict[str, Any]:
  return {
      "btType": "BTMIndividualQuery-138",
      "deterministicIds": [DEFAULT_PLANES[plane_name]],
  }


def _q_created_by(
    feature_id: str, entity_type: str = "FACE"
) -> dict[str, Any]:
  return {
      "btType": "BTMIndividualQuery-138",
      "queryString": (
          f'query = qCreatedBy(makeId("{feature_id}"),'
          f" EntityType.{entity_type});"
      ),
  }


def _build_sketch_entity(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Builds BTMSketch entity dict(s) from a declarative JSON spec."""
  kind = str(spec.get("type") or "").strip().lower()
  eid = str(spec.get("id") or spec.get("entity_id") or f"ent_{kind}")
  is_const = bool(spec.get("is_construction", False))

  if kind == "origin":
    return [{
        "btType": "BTMSketchPoint-158",
        "entityId": eid or "Origin",
        "x": 0.0,
        "y": 0.0,
        "isConstruction": True,
        "isFromEndpoint": False,
    }]
  if kind == "point":
    return [{
        "btType": "BTMSketchPoint-158",
        "entityId": eid,
        "x": float(spec.get("x_mm", 0.0)) * 0.001,
        "y": float(spec.get("y_mm", 0.0)) * 0.001,
        "isConstruction": is_const,
        "isFromEndpoint": False,
    }]
  if kind == "line":
    x1 = float(spec.get("x1_mm", 0.0))
    y1 = float(spec.get("y1_mm", 0.0))
    x2 = float(spec.get("x2_mm", 10.0))
    y2 = float(spec.get("y2_mm", 0.0))
    dx, dy = (x2 - x1) * 0.001, (y2 - y1) * 0.001
    length = math.hypot(dx, dy)
    ux, uy = (dx / length, dy / length) if length >= 1e-9 else (1.0, 0.0)
    return [{
        "btType": "BTMSketchCurveSegment-155",
        "entityId": eid,
        "startPointId": f"{eid}.start",
        "endPointId": f"{eid}.end",
        "startParam": 0.0,
        "endParam": max(length, 1e-6),
        "isConstruction": is_const,
        "geometry": {
            "btType": "BTCurveGeometryLine-117",
            "pntX": x1 * 0.001,
            "pntY": y1 * 0.001,
            "dirX": ux,
            "dirY": uy,
        },
    }]
  if kind == "circle":
    cx = float(spec.get("cx_mm", 0.0))
    cy = float(spec.get("cy_mm", 0.0))
    radius = float(spec.get("radius_mm", spec.get("diameter_mm", 20.0) / 2.0))
    return [{
        "btType": "BTMSketchCurve-4",
        "entityId": eid,
        "centerId": f"{eid}.center",
        "isConstruction": is_const,
        "geometry": {
            "btType": "BTCurveGeometryCircle-115",
            "xCenter": cx * 0.001,
            "yCenter": cy * 0.001,
            "xDir": 1.0,
            "yDir": 0.0,
            "radius": radius * 0.001,
            "clockwise": False,
        },
    }]
  if kind == "arc":
    cx = float(spec.get("cx_mm", 0.0))
    cy = float(spec.get("cy_mm", 0.0))
    radius = float(spec.get("radius_mm", 10.0))
    start_rad = math.radians(float(spec.get("start_deg", 0.0)))
    end_rad = math.radians(float(spec.get("end_deg", 180.0)))
    return [{
        "btType": "BTMSketchCurveSegment-155",
        "entityId": eid,
        "startPointId": f"{eid}.start",
        "endPointId": f"{eid}.end",
        "centerId": f"{eid}.center",
        "startParam": start_rad,
        "endParam": end_rad,
        "isConstruction": is_const,
        "geometry": {
            "btType": "BTCurveGeometryCircle-115",
            "xCenter": cx * 0.001,
            "yCenter": cy * 0.001,
            "xDir": 1.0,
            "yDir": 0.0,
            "radius": radius * 0.001,
            "clockwise": bool(spec.get("clockwise", False)),
        },
    }]
  if kind == "rectangle":
    x1 = float(spec.get("x1_mm", -10.0))
    y1 = float(spec.get("y1_mm", -10.0))
    x2 = float(spec.get("x2_mm", 10.0))
    y2 = float(spec.get("y2_mm", 10.0))
    if "width_mm" in spec and "height_mm" in spec:
      cx = float(spec.get("cx_mm", 0.0))
      cy = float(spec.get("cy_mm", 0.0))
      hw = float(spec["width_mm"]) / 2.0
      hh = float(spec["height_mm"]) / 2.0
      x1, y1, x2, y2 = cx - hw, cy - hh, cx + hw, cy + hh
    return (
        _build_sketch_entity({
            "type": "line",
            "id": f"{eid}_b",
            "x1_mm": x1,
            "y1_mm": y1,
            "x2_mm": x2,
            "y2_mm": y1,
            "is_construction": is_const,
        })
        + _build_sketch_entity({
            "type": "line",
            "id": f"{eid}_r",
            "x1_mm": x2,
            "y1_mm": y1,
            "x2_mm": x2,
            "y2_mm": y2,
            "is_construction": is_const,
        })
        + _build_sketch_entity({
            "type": "line",
            "id": f"{eid}_t",
            "x1_mm": x2,
            "y1_mm": y2,
            "x2_mm": x1,
            "y2_mm": y2,
            "is_construction": is_const,
        })
        + _build_sketch_entity({
            "type": "line",
            "id": f"{eid}_l",
            "x1_mm": x1,
            "y1_mm": y2,
            "x2_mm": x1,
            "y2_mm": y1,
            "is_construction": is_const,
        })
    )
  raise ValueError(
      f"Unsupported sketch entity type {kind!r}. Supported: origin, point,"
      " line, circle, arc, rectangle."
  )


def _auto_rect_constraints(spec: Mapping[str, Any]) -> list[dict[str, Any]]:
  """Generates standard COINCIDENT + H/V constraints for a rectangle spec."""
  eid = str(spec.get("id") or spec.get("entity_id") or "ent_rectangle")
  b, r, t, l = f"{eid}_b", f"{eid}_r", f"{eid}_t", f"{eid}_l"
  cons: list[dict[str, Any]] = [
      _build_sketch_constraint({
          "type": "COINCIDENT",
          "id": f"{eid}_c1",
          "first": f"{b}.end",
          "second": f"{r}.start",
      }),
      _build_sketch_constraint({
          "type": "COINCIDENT",
          "id": f"{eid}_c2",
          "first": f"{r}.end",
          "second": f"{t}.start",
      }),
      _build_sketch_constraint({
          "type": "COINCIDENT",
          "id": f"{eid}_c3",
          "first": f"{t}.end",
          "second": f"{l}.start",
      }),
      _build_sketch_constraint({
          "type": "COINCIDENT",
          "id": f"{eid}_c4",
          "first": f"{l}.end",
          "second": f"{b}.start",
      }),
      _build_sketch_constraint(
          {"type": "HORIZONTAL", "id": f"{eid}_hb", "first": b}
      ),
      _build_sketch_constraint(
          {"type": "HORIZONTAL", "id": f"{eid}_ht", "first": t}
      ),
      _build_sketch_constraint(
          {"type": "VERTICAL", "id": f"{eid}_vr", "first": r}
      ),
      _build_sketch_constraint(
          {"type": "VERTICAL", "id": f"{eid}_vl", "first": l}
      ),
  ]
  if spec.get("width_expr"):
    cons.append(
        _build_sketch_constraint({
            "type": "LENGTH",
            "id": f"{eid}_len_w",
            "first": b,
            "expression": str(spec["width_expr"]),
        })
    )
  if spec.get("height_expr"):
    cons.append(
        _build_sketch_constraint({
            "type": "LENGTH",
            "id": f"{eid}_len_h",
            "first": r,
            "expression": str(spec["height_expr"]),
        })
    )
  if bool(spec.get("fix_corners", False)):
    cons.append(
        _build_sketch_constraint(
            {"type": "FIX", "id": f"{eid}_fix1", "first": f"{b}.start"}
        )
    )
    cons.append(
        _build_sketch_constraint(
            {"type": "FIX", "id": f"{eid}_fix2", "first": f"{r}.end"}
        )
    )
  return cons


def _build_sketch_constraint(spec: Mapping[str, Any]) -> dict[str, Any]:
  """Builds a BTMSketchConstraint-2 dict with Onshape sign-rule enforcement."""
  ctype = str(spec.get("type") or "").strip().upper()
  cid = str(spec.get("id") or f"con_{ctype.lower()}")
  first = str(spec.get("first") or spec.get("localFirst") or "")
  second = str(spec.get("second") or spec.get("localSecond") or "")
  expr = str(spec.get("expression") or spec.get("expr") or "")

  if ctype == "SYMMETRIC":
    raise ValueError(
        "Onshape BTMSketchConstraint-2 does not support 'SYMMETRIC'; use "
        "'MIDPOINT' or half-width 'DISTANCE' expressions instead."
    )
  if ctype in ("LENGTH", "DISTANCE", "RADIUS", "DIAMETER") and (
      _NEGATIVE_VAR_RE.match(expr) or expr.strip().startswith("-")
  ):
    raise ValueError(
        f"Onshape sketch {ctype} expression {expr!r} must be a positive "
        "magnitude (never '-#var'); set signed initial coordinates on entities."
    )

  if ctype == "COINCIDENT_ORIGIN":
    return {
        "btType": "BTMSketchConstraint-2",
        "constraintType": "COINCIDENT",
        "entityId": cid,
        "parameters": [
            {
                "btType": "BTMParameterString-149",
                "parameterId": "localFirst",
                "value": first,
            },
            {
                "btType": "BTMParameterQueryList-148",
                "parameterId": "externalSecond",
                "queries": [{
                    "btType": "BTMIndividualQuery-138",
                    "deterministicIds": ["IB"],
                }],
            },
        ],
    }

  params: list[dict[str, Any]] = []
  if first:
    params.append({
        "btType": "BTMParameterString-149",
        "parameterId": "localFirst",
        "value": first,
    })
  if second:
    params.append({
        "btType": "BTMParameterString-149",
        "parameterId": "localSecond",
        "value": second,
    })
  if ctype in ("LENGTH", "DISTANCE"):
    params.append({
        "btType": "BTMParameterEnum-145",
        "enumName": "DimensionDirection",
        "parameterId": "direction",
        "value": str(spec.get("direction") or "MINIMUM").upper(),
    })
    params.append({
        "btType": "BTMParameterQuantity-147",
        "expression": expr,
        "parameterId": "length",
    })
  elif ctype in ("RADIUS", "DIAMETER"):
    params.append({
        "btType": "BTMParameterQuantity-147",
        "expression": expr,
        "parameterId": "length",
    })
  elif ctype == "ANGLE":
    params.append({
        "btType": "BTMParameterQuantity-147",
        "expression": expr,
        "parameterId": "angle",
    })

  return {
      "btType": "BTMSketchConstraint-2",
      "constraintType": ctype,
      "entityId": cid,
      "parameters": params,
  }


def _extract_variable_references(expression: str) -> list[str]:
  """Extracts unique `#variable` names referenced in an Onshape expression."""
  if not expression:
    return []
  stripped = _QUOTED_STR_RE.sub("", expression)
  refs: list[str] = []
  seen: set[str] = set()
  for ref in _VAR_REF_RE.findall(stripped):
    if ref not in seen:
      seen.add(ref)
      refs.append(ref)
  return refs


def _find_dependency_cycle(
    nodes: Sequence[str],
    deps_by_node: Mapping[str, Sequence[str]],
) -> list[str]:
  """Finds one concrete dependency cycle path among `nodes`."""
  remaining = set(nodes)
  visit_state: dict[str, int] = {}  # 1 = visiting, 2 = done
  path: list[str] = []
  path_index: dict[str, int] = {}

  def _dfs(node: str) -> list[str]:
    visit_state[node] = 1
    path_index[node] = len(path)
    path.append(node)
    for dep in deps_by_node.get(node, ()):
      if dep not in remaining:
        continue
      state = visit_state.get(dep, 0)
      if state == 1:
        return path[path_index[dep] :] + [dep]
      if state == 0:
        found = _dfs(dep)
        if found:
          return found
    path.pop()
    path_index.pop(node, None)
    visit_state[node] = 2
    return []

  for node in nodes:
    if visit_state.get(node, 0) == 0:
      found = _dfs(node)
      if found:
        return found
  return []


def _order_and_validate_variable_studio_payload(
    payload_vars: Sequence[Mapping[str, Any]],
    *,
    external_var_names: frozenset[str] = frozenset(),
) -> tuple[list[dict[str, Any]], bool, dict[str, list[str]], list[str]]:
  """Topologically orders Variable Studio rows and validates `#variable` refs.

  Uses Kahn's algorithm with a min-heap keyed by original index so variables
  referenced via `#name` always precede variables that reference them while
  preserving the caller's relative ordering on ties.

  Args:
    payload_vars: Candidate Variable Studio variable entries to POST.
    external_var_names: Variable names available from referenced/linked Variable
      Studios that are valid `#ref` targets even though they are not part of
      this studio's own POST body.

  Returns:
    Tuple of `(ordered_vars, was_reordered, missing_refs_by_var, cycle_path)`.
  """
  dedup_by_name: dict[str, dict[str, Any]] = {}
  ordered_names: list[str] = []
  unnamed_entries: list[dict[str, Any]] = []
  for raw_item in payload_vars:
    item = dict(raw_item)
    vname = str(item.get("name") or "").strip()
    if not vname:
      unnamed_entries.append(item)
      continue
    if vname not in dedup_by_name:
      ordered_names.append(vname)
    dedup_by_name[vname] = item

  name_to_idx = {name: idx for idx, name in enumerate(ordered_names)}
  defined_names = set(ordered_names) | set(external_var_names)

  missing_refs_by_var: dict[str, list[str]] = {}
  deps_by_node: dict[str, list[str]] = {name: [] for name in ordered_names}
  dependents: dict[str, list[str]] = {name: [] for name in ordered_names}
  indegree: dict[str, int] = {name: 0 for name in ordered_names}

  for vname in ordered_names:
    expr = str(dedup_by_name[vname].get("expression") or "")
    refs = _extract_variable_references(expr)
    missing = [ref for ref in refs if ref not in defined_names]
    if missing:
      missing_refs_by_var[vname] = missing
    for ref in refs:
      if ref in name_to_idx:
        deps_by_node[vname].append(ref)
        dependents[ref].append(vname)
        indegree[vname] += 1

  ready_heap: list[tuple[int, str]] = [
      (name_to_idx[name], name) for name in ordered_names if indegree[name] == 0
  ]
  heapq.heapify(ready_heap)
  sorted_names: list[str] = []

  while ready_heap:
    _, curr = heapq.heappop(ready_heap)
    sorted_names.append(curr)
    for dependent in dependents[curr]:
      indegree[dependent] -= 1
      if indegree[dependent] == 0:
        heapq.heappush(ready_heap, (name_to_idx[dependent], dependent))

  if len(sorted_names) < len(ordered_names):
    remaining_nodes = [name for name in ordered_names if indegree[name] > 0]
    cycle_path = _find_dependency_cycle(remaining_nodes, deps_by_node)
    if not cycle_path:
      cycle_path = remaining_nodes + [remaining_nodes[0]]
    original_list = [dedup_by_name[n] for n in ordered_names] + unnamed_entries
    return original_list, False, missing_refs_by_var, cycle_path

  was_reordered = sorted_names != ordered_names
  sorted_payload = [dedup_by_name[n] for n in sorted_names] + unnamed_entries
  return sorted_payload, was_reordered, missing_refs_by_var, []


def _attach_oauth_status_fields(
    payload: dict[str, Any],
    info: Mapping[str, Any],
    *,
    client: OnshapeRestClient | None = None,
) -> dict[str, Any]:
  """Attaches sanitized OAuth2 auth status and guidance fields (no secrets)."""
  configured = bool(info.get("configured", False))
  auth_mode = str(info.get("auth_mode") or ("hmac" if configured else "none"))
  payload["auth_mode"] = auth_mode
  payload["oauth_configured"] = bool(info.get("oauth_configured", False))
  payload["oauth_app_configured"] = bool(
      info.get("oauth_app_configured", False)
  )
  expires_in_s = (
      client.oauth_expires_in_s
      if (client is not None and client.auth_mode == "oauth2")
      else info.get("oauth_expires_in_s")
  )
  if expires_in_s is not None:
    payload["oauth_expires_in_s"] = expires_in_s
  if info.get("oauth_configured") or info.get("oauth_expired"):
    payload["oauth_expired"] = bool(info.get("oauth_expired", False))
    payload["oauth_has_refresh_token"] = bool(
        info.get("oauth_has_refresh_token", False)
    )
  if not configured:
    for key in (
        "oauth2_guidance",
        "oauth_authorize_url",
        "oauth_state",
        "oauth_code_challenge",
        "oauth_code_challenge_method",
    ):
      if info.get(key):
        payload[key] = info[key]
  return payload


class OnshapeStatefulSession:
  """Stateful per-conversation PTC Onshape Enterprise CAD session."""

  def __init__(
      self,
      *,
      scratch_dir: str = "",
      base_url: str = "",
      creds_path: str = "",
      access_key: str = "",
      secret_key: str = "",
      oauth_path: str = "",
      allow_public_onshape: bool = False,
  ) -> None:
    self.scratch_dir = os.path.abspath(
        scratch_dir or tempfile.mkdtemp(prefix="gemcad_onshape_")
    )
    os.makedirs(self.scratch_dir, exist_ok=True)
    self._explicit_base_url = base_url.strip()
    self._explicit_creds_path = creds_path.strip()
    self._explicit_access_key = access_key.strip()
    self._explicit_secret_key = secret_key.strip()
    self._explicit_oauth_path = oauth_path.strip()
    self.allow_public_onshape = bool(allow_public_onshape)

    self._client: OnshapeRestClient | None = None
    self._cred_info: dict[str, Any] = {}
    self.active_base_url: str = (
        self._explicit_base_url or get_default_base_url()
    )
    self.active_did: str = ""
    self.active_wvm: str = "w"
    self.active_wvmid: str = ""
    self.active_eid: str = ""
    self.active_element_type: str = ""
    self._last_partstudio_by_doc: dict[tuple[str, str], str] = {}
    self._closed = False

  def close(self) -> None:
    self._closed = True
    self._client = None

  def _ensure_client(
      self, *, allow_public_override: bool | None = None
  ) -> OnshapeRestClient:
    allow_pub = (
        self.allow_public_onshape
        if allow_public_override is None
        else bool(allow_public_override)
    )
    if self._client is not None and (
        allow_public_override is None
        or self._client.allow_public_onshape == allow_pub
    ):
      return self._client
    info = discover_onshape_credentials(
        creds_path=self._explicit_creds_path,
        access_key=self._explicit_access_key,
        secret_key=self._explicit_secret_key,
        base_url=self._explicit_base_url,
        oauth_path=self._explicit_oauth_path,
    )
    self._cred_info = info
    if not info["configured"]:
      detail = f" {info['error']}" if info.get("error") else ""
      remediation = get_credentials_remediation()
      raise OnshapeApiError(
          f"Onshape API credentials are not configured.{detail} {remediation}",
          error_code=ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE,
          needs_setup=True,
          remediation=remediation,
      )
    if info.get("auth_mode") == "oauth2":
      self._client = OnshapeRestClient(
          auth_mode="oauth2",
          base_url=info["base_url"],
          allow_public_onshape=allow_pub,
          oauth_access_token=str(info.get("oauth_access_token") or ""),
          oauth_refresh_token=str(info.get("oauth_refresh_token") or ""),
          oauth_expires_at=float(info.get("oauth_expires_at") or 0.0),
          oauth_client_id=str(info.get("oauth_client_id") or ""),
          oauth_client_secret=str(info.get("oauth_client_secret") or ""),
          oauth_token_url=str(info.get("oauth_token_url") or ""),
          oauth_path=self._explicit_oauth_path,
      )
    else:
      self._client = OnshapeRestClient(
          access_key=info["access_key"],
          secret_key=info["secret_key"],
          base_url=info["base_url"],
          allow_public_onshape=allow_pub,
      )
    self.active_base_url = info["base_url"]
    return self._client

  def _resolve_target(
      self,
      *,
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      require_eid: bool = True,
      require_workspace: bool = False,
  ) -> tuple[str, str, str, str, str]:
    """Resolves `(base_url, did, wvm, wvmid, eid)` from args or active state."""
    norm_wvm = _normalize_wvm(wvm)
    clean_did = did.strip()
    clean_wvmid = wvmid.strip()
    clean_eid = eid.strip()
    clean_url = url.strip()

    base = self.active_base_url
    parsed_url: dict[str, str] | None = None
    if clean_url:
      parsed_url = parse_onshape_url(clean_url)
      base = parsed_url["base_url"]
      _check_onshape_host_policy(
          base,
          allow_public_onshape=(
              self.allow_public_onshape
              or bool(getattr(self._client, "allow_public_onshape", False))
          ),
          require_base_only=True,
      )
      r_did = parsed_url["did"]
    else:
      r_did = clean_did or self.active_did

    switching_doc = bool(self.active_did and r_did and r_did != self.active_did)
    if parsed_url is not None and parsed_url["wvmid"]:
      r_wvm = parsed_url["wvm"]
      r_wvmid = parsed_url["wvmid"]
    else:
      active_wvm = "" if switching_doc else _normalize_wvm(self.active_wvm)
      active_wvmid = "" if switching_doc else self.active_wvmid
      same_wvmid = not clean_wvmid or clean_wvmid == active_wvmid
      same_wvm = not norm_wvm or norm_wvm == active_wvm
      r_wvm = norm_wvm or (active_wvm if same_wvmid else "") or "w"
      r_wvmid = clean_wvmid or (active_wvmid if same_wvm else "")

    fallback_eid = "" if switching_doc else self.active_eid
    r_eid = (
        (parsed_url["eid"] if parsed_url is not None else "")
        or clean_eid
        or fallback_eid
    )

    if not r_did or not r_wvmid:
      raise ValueError(
          "Missing Onshape document context (`url` or `did` + `wvmid`). Call "
          "onshape_create_or_open_document() or pass a full Onshape URL."
      )
    if require_eid and not r_eid:
      raise ValueError(
          "Missing Onshape element/tab ID (`eid`). "
          "Pass a full tab URL or `eid`."
      )
    if require_workspace and r_wvm != "w":
      raise ValueError(
          f"Write operations require a Workspace ('w'), got {r_wvm!r}. "
          "Open a writable workspace URL or branch a DEV workspace first."
      )
    if parsed_url is not None:
      prev_active_eid = self.active_eid
      self.active_base_url = base
      self.active_did = r_did
      self.active_wvm = r_wvm
      if r_wvmid:
        self.active_wvmid = r_wvmid
      if r_eid:
        self.active_eid = r_eid
      elif switching_doc:
        self.active_eid = ""
      if switching_doc or self.active_eid != prev_active_eid:
        self.active_element_type = ""
    return base, r_did, r_wvm, r_wvmid, r_eid

  def _quota_meta(self) -> dict[str, Any]:
    calls = self._client.api_call_count if self._client is not None else 0
    return {
        "api_calls_this_session": calls,
        "enterprise_annual_quota_per_seat": ENTERPRISE_ANNUAL_API_QUOTA_PER_SEAT,
        "quota_warning": (
            calls >= 200
            and "High API call volume this session; prefer STEP-first local "
            "iteration to preserve the 10k/yr/seat Enterprise quota."
        )
        or "",
    }

  # -------------------------------------------------------------------------
  # 14 Stateful MCP Tools
  # -------------------------------------------------------------------------

  def onshape_session_info(self) -> dict[str, Any]:
    """Returns active Onshape Enterprise session context, creds & API call count."""
    info = discover_onshape_credentials(
        creds_path=self._explicit_creds_path,
        access_key=self._explicit_access_key,
        secret_key=self._explicit_secret_key,
        base_url=self._explicit_base_url,
        oauth_path=self._explicit_oauth_path,
    )
    self._cred_info = info
    active_url = ""
    if self.active_did and self.active_wvmid:
      active_url = (
          f"{self.active_base_url}/documents/{self.active_did}/"
          f"{self.active_wvm}/{self.active_wvmid}"
      )
      if self.active_eid:
        active_url += f"/e/{self.active_eid}"
    configured = bool(info["configured"])
    out: dict[str, Any] = {
        "status": "ok" if configured else "needs_credentials",
        "configured": configured,
        "credentials_configured": configured,
        "ready_for_api_calls": configured,
        "needs_setup": not configured,
        "credential_source": info["source"],
        "oauth_featurescript_mcp_configured": info["oauth_mcp_configured"],
        "base_url": self.active_base_url or info["base_url"],
        "active_document": {
            "did": self.active_did,
            "wvm": self.active_wvm,
            "wvmid": self.active_wvmid,
            "eid": self.active_eid,
            "element_type": self.active_element_type,
            "ui_url": active_url,
        },
        "scratch_dir": self.scratch_dir,
        **self._quota_meta(),
    }
    if not _is_external_mode():
      out["is_google_enterprise"] = is_google_enterprise_host(
          urllib.parse.urlparse(
              self.active_base_url or info["base_url"]
          ).hostname
          or ""
      )
    _attach_oauth_status_fields(out, info, client=self._client)
    if not configured:
      out["error_code"] = ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE
      out["error"] = (
          info.get("error") or "Onshape API credentials are not configured."
      )
      out["remediation"] = get_credentials_remediation()
      out.update(
          build_onshape_keyless_guidance(bool(info["oauth_mcp_configured"]))
      )
    return out

  def onshape_entitlement_audit(
      self,
      probe_live: bool = True,
      allow_public_onshape: bool = False,
      action: str = "audit",
      base_url: str = "",
      state: str = "",
      scope: str = "",
  ) -> dict[str, Any]:
    """Audits Onshape Enterprise auth/seat tier OR runs OAuth2 PKCE actions.

    Args:
      probe_live: If True (in `action='audit'`), queries
        `/api/v6/users/sessioninfo` to verify live HMAC or OAuth2 Bearer
        authentication and check whether the seat is Full or Light.
      allow_public_onshape: Must stay False for Google business data.
      action: One of `'audit'` (default), `'oauth_start'` (generate PKCE S256
        authorize URL + server-generated CSRF state), `'oauth_exchange_code'`
        (exchange the out-of-band OAuth code stored via `gemcad_manage_secrets`
        key `'onshape.oauth_code'` or `GEMCAD_ONSHAPE_OAUTH_CODE` using the
        locally persisted PKCE verifier for `state`), `'oauth_refresh'` (refresh
        & persist rotated OAuth2 tokens), or `'oauth_status'` (inspect OAuth2
        status).
      base_url: Optional target Onshape Enterprise base URL override.
      state: Server-generated OAuth2 CSRF state returned by
        `action='oauth_start'` (required for `action='oauth_exchange_code'`;
        rejected on `action='oauth_start'`).
      scope: Optional space-delimited OAuth2 scopes (for
        `action='oauth_start'`).

    Returns:
      Structured entitlement/compliance report or OAuth2 action result.
    """
    act = (action or "audit").strip().lower()
    eff_base = (base_url or self._explicit_base_url).strip()

    if act == "oauth_start":
      if str(state or "").strip():
        raise ValueError(
            "Caller-supplied OAuth2 `state` override is not permitted for"
            " `action='oauth_start'`; CSRF state is generated strictly on the"
            " server."
        )
      target_base = (
          eff_base or self.active_base_url or get_default_base_url()
      ).rstrip("/")
      try:
        auth_info = build_onshape_oauth_authorize_url(
            base_url=target_base,
            scope=scope,
            oauth_path=self._explicit_oauth_path,
            allow_public_onshape=allow_public_onshape,
            persist_state=True,
        )
      except ValueError as err:
        missing_payload: dict[str, Any] = {
            "status": "needs_credentials",
            "action": "oauth_start",
            "configured": False,
            "credentials_configured": False,
            "ready_for_api_calls": False,
            "needs_setup": True,
            "base_url": target_base,
            "error_code": ONSHAPE_OAUTH_APP_MISSING_ERROR_CODE,
            "error": str(err),
            "remediation": get_credentials_remediation(),
        }
        missing_payload.update(
            build_onshape_oauth2_guidance(
                base_url=target_base,
                oauth_path=self._explicit_oauth_path,
                allow_public_onshape=allow_public_onshape,
            )
        )
        return missing_payload
      return {
          "status": "ok",
          "action": "oauth_start",
          **auth_info,
          "next_step": (
              "Open `oauth_authorize_url` in your browser and authorize"
              " Onshape. Then call `gemcad_manage_secrets` for key"
              " `'onshape.oauth_code'` so the user enters the callback code"
              " locally (or set `GEMCAD_ONSHAPE_OAUTH_CODE` in CLI"
              " environments) without pasting it in chat, and call"
              " onshape_entitlement_audit(action='oauth_exchange_code',"
              " state='<state>')."
          ),
          "next_action": {
              "tool": "gemcad_manage_secrets",
              "arguments": {
                  "title": "Onshape OAuth Authorization Code",
                  "keys": [{
                      "key": "onshape.oauth_code",
                      "label": "Onshape OAuth Authorization Code",
                      "hint": (
                          "Single-use callback code from the Onshape redirect"
                          " URL; automatically purged after exchange."
                      ),
                  }],
              },
          },
          **self._quota_meta(),
      }

    if act == "oauth_exchange_code":
      env_oauth_code = os.environ.get("GEMCAD_ONSHAPE_OAUTH_CODE", "").strip()
      stored_oauth_code = (
          ""
          if env_oauth_code
          else _get_secret_store_value("onshape.oauth_code")
      )
      resolved_code = env_oauth_code or stored_oauth_code
      if not resolved_code:
        return {
            "ok": False,
            "status": "error",
            "action": "oauth_exchange_code",
            "error_code": "missing_oauth_code",
            "error": (
                "No Onshape OAuth2 authorization code found in local secret"
                " storage (`onshape.oauth_code`) or"
                " `GEMCAD_ONSHAPE_OAUTH_CODE`. Open the inline vault card via"
                " `gemcad_manage_secrets` so the user enters the callback code"
                " locally (never paste OAuth codes in chat), then retry"
                " `onshape_entitlement_audit(action='oauth_exchange_code',"
                " state=...)`."
            ),
            "next_action": {
                "tool": "gemcad_manage_secrets",
                "arguments": {
                    "title": "Onshape OAuth Authorization Code",
                    "keys": [{
                        "key": "onshape.oauth_code",
                        "label": "Onshape OAuth Authorization Code",
                        "hint": (
                            "Single-use callback code from the Onshape"
                            " redirect URL; purged immediately after exchange."
                        ),
                    }],
                },
            },
            **self._quota_meta(),
        }
      try:
        exchanged = exchange_onshape_oauth_code(
            code=resolved_code,
            state=state,
            base_url=eff_base,
            oauth_path=self._explicit_oauth_path,
            allow_public_onshape=allow_public_onshape,
        )
      finally:
        if stored_oauth_code:
          _delete_secret_store_value("onshape.oauth_code")
      self._client = None
      self.active_base_url = exchanged["base_url"]
      return {
          **exchanged,
          "action": "oauth_exchange_code",
          **self._quota_meta(),
      }

    if act == "oauth_refresh":
      target_base = (
          eff_base or self.active_base_url or get_default_base_url()
      ).rstrip("/")
      refreshed = refresh_onshape_oauth_token(
          base_url=target_base,
          oauth_path=self._explicit_oauth_path,
          allow_public_onshape=allow_public_onshape,
      )
      self._client = None
      self.active_base_url = refreshed["base_url"]
      return {
          "status": "ok",
          "action": "oauth_refresh",
          "configured": True,
          "credentials_configured": True,
          "ready_for_api_calls": True,
          "needs_setup": False,
          "credential_source": "oauth2",
          "auth_mode": "oauth2",
          "oauth_configured": True,
          "oauth_expires_in_s": refreshed["expires_in_s"],
          "has_refresh_token": bool(refreshed.get("refresh_token")),
          "rotated": bool(refreshed.get("rotated")),
          "base_url": refreshed["base_url"],
          "host_key": refreshed["host_key"],
          "scope": refreshed.get("scope", ""),
          "oauth_path": refreshed["oauth_path"],
          **self._quota_meta(),
      }

    if act not in ("audit", "oauth_status"):
      raise ValueError(
          f"Unknown onshape_entitlement_audit action {action!r}. Choose: "
          "audit, oauth_start, oauth_exchange_code, oauth_refresh, "
          "oauth_status."
      )
    if base_url.strip():
      _check_onshape_host_policy(
          base_url.strip(),
          allow_public_onshape=allow_public_onshape,
          require_base_only=True,
      )

    info = discover_onshape_credentials(
        creds_path=self._explicit_creds_path,
        access_key=self._explicit_access_key,
        secret_key=self._explicit_secret_key,
        base_url=eff_base,
        oauth_path=self._explicit_oauth_path,
    )
    configured = bool(info["configured"])
    host = urllib.parse.urlparse(info["base_url"]).hostname or ""
    external_mode = _is_external_mode()
    report: dict[str, Any] = {
        "status": "ok" if configured else "needs_credentials",
        "configured": configured,
        "credentials_configured": configured,
        "ready_for_api_calls": configured,
        "needs_setup": not configured,
        "credential_source": info["source"],
        "base_url": info["base_url"],
        "oauth_featurescript_mcp_url": ONSHAPE_LABS_MCP_URL,
        "oauth_featurescript_mcp_configured": info["oauth_mcp_configured"],
        "caveats": [
            (
                "Enterprise Full seats include 10,000 API calls/year"
                " ($0.06/call overage); prefer consolidated reads and"
                " STEP-first iteration."
            ),
            (
                "Onshape cloud FEA solve is UI-only (no REST endpoint); export "
                "STEP via onshape_export_cad_and_handoff and solve in "
                "calculix_gmsh_run_fea."
            ),
        ],
    }
    if not external_mode:
      corp_mod = _load_corp_onshape()
      report["is_google_enterprise_host"] = is_google_enterprise_host(host)
      report["vsa_bug"] = str(getattr(corp_mod, "VSA_BUG", "b/542630733"))
      report["internal_hub"] = str(
          getattr(corp_mod, "INTERNAL_HUB_URL", "docs.local")
      )
      report["license_request"] = str(
          getattr(corp_mod, "LICENSE_REQUEST_URL", "docs.local")
      )
      report["known_google_enterprises"] = sorted(
          getattr(corp_mod, "GOOGLE_ENTERPRISE_HOSTS", GOOGLE_ENTERPRISE_HOSTS)
      )
    if act == "oauth_status":
      report["action"] = "oauth_status"
    _attach_oauth_status_fields(report, info, client=self._client)
    if not configured:
      report["error_code"] = ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE
      report["error"] = (
          info.get("error") or "Onshape API credentials are not configured."
      )
      report["remediation"] = get_credentials_remediation()
      report["next_action"] = _onshape_vault_next_action()
      report.update(
          build_onshape_keyless_guidance(bool(info["oauth_mcp_configured"]))
      )
      report.update(self._quota_meta())
      return report

    if act == "oauth_status":
      report.update(self._quota_meta())
      return report

    if probe_live:
      try:
        client = self._ensure_client(allow_public_override=allow_public_onshape)
        session_info = client.request("GET", "/api/v6/users/sessioninfo")
        is_light = bool(session_info.get("isLight", False))
        report["live_auth_ok"] = True
        report["ready_for_api_calls"] = True
        report["needs_setup"] = False
        if (
            client.auth_mode == "oauth2"
            and client.oauth_expires_in_s is not None
        ):
          report["oauth_expires_in_s"] = client.oauth_expires_in_s
        report["user"] = {
            "id": session_info.get("id", ""),
            "name": session_info.get("name", ""),
            "email": session_info.get("email", ""),
            "company_id": session_info.get("companyId", ""),
            "is_light_user": is_light,
            "seat_tier": "Light (read-only)" if is_light else "Full (edit)",
        }
        if is_light:
          report["warning"] = (
              "Account has a Light (read-only) Onshape license ($350/yr): "
              "inspection and STEP export work, but creating/editing CAD "
              "requires a Full Enterprise seat ($3,500/yr)."
          )
      except OnshapeApiError as err:
        report["status"] = "error"
        report["live_auth_ok"] = False
        report["ready_for_api_calls"] = False
        report["error"] = str(err)
        _attach_api_error_fields(report, err)
        if err.needs_setup or err.status_code in (401, 403):
          report["needs_setup"] = True
          report["remediation"] = (
              err.remediation or get_credentials_remediation()
          )
    report.update(self._quota_meta())
    return report

  def onshape_list_documents_and_elements(
      self,
      url: str = "",
      did: str = "",
      wvm: str = "w",
      wvmid: str = "",
      query: str = "",
      folder_id: str = "",
      limit: int = 20,
      offset: int = 0,
  ) -> dict[str, Any]:
    """Lists tabs/workspaces in a document OR searches documents/folders.

    Args:
      url: Optional Onshape document URL to list elements and workspaces for.
      did: Optional 24-char document ID (alternative to `url`).
      wvm: Workspace ('w'), Version ('v'), or Microversion ('m').
      wvmid: Workspace/version/microversion ID (auto-resolved if omitted).
      query: Optional document search string when listing documents.
      folder_id: Optional folder node ID (e.g. GDM Scrapyard
        `'03d08dd35f8667fd3e5e61fe'`) to list documents inside a folder.
      limit: Maximum number of documents returned in list mode, clamped to 1..20
        (max 20 Onshape API limit).
      offset: Zero-based pagination offset for list mode (pass `next_offset`
        from a previous response to fetch the next page).

    Returns:
      Dictionary of document elements/workspaces or folder/search listings.
    """
    client = self._ensure_client()
    if url.strip() or did.strip():
      base = self.active_base_url
      r_did = did.strip()
      r_wvm = (wvm or "w").lower()
      r_wvmid = wvmid.strip()
      if url.strip():
        parsed = parse_onshape_url(url)
        base, r_did, r_wvm, r_wvmid = (
            parsed["base_url"],
            parsed["did"],
            parsed["wvm"],
            parsed["wvmid"],
        )
        _check_onshape_host_policy(
            base,
            allow_public_onshape=(
                self.allow_public_onshape
                or bool(getattr(self._client, "allow_public_onshape", False))
            ),
            require_base_only=True,
        )
      workspaces = client.request(
          "GET",
          f"/api/v6/documents/d/{r_did}/workspaces",
          base_url_override=base,
      )
      if not r_wvmid and isinstance(workspaces, list) and workspaces:
        r_wvmid = str(workspaces[0].get("id") or "")
      elements = client.request(
          "GET",
          f"/api/v6/documents/d/{r_did}/{r_wvm}/{r_wvmid}/elements",
          base_url_override=base,
      )
      elem_summaries = [
          {
              "id": e.get("id", ""),
              "name": e.get("name", ""),
              "element_type": e.get("elementType", e.get("type", "")),
              "data_type": e.get("dataType", ""),
              "ui_url": f"{base}/documents/{r_did}/{r_wvm}/{r_wvmid}/e/{e.get('id', '')}",
          }
          for e in (elements if isinstance(elements, list) else [])
      ]
      return {
          "status": "ok",
          "mode": "document_elements",
          "base_url": base,
          "did": r_did,
          "wvm": r_wvm,
          "wvmid": r_wvmid,
          "workspaces": [
              {"id": w.get("id", ""), "name": w.get("name", "")}
              for w in (workspaces if isinstance(workspaces, list) else [])
          ],
          "elements": elem_summaries,
          **self._quota_meta(),
      }

    raw_limit = int(limit)
    clamped_limit = max(1, min(raw_limit, _ONSHAPE_DOCS_MAX_LIMIT))
    eff_offset = max(0, int(offset))
    clean_folder_id = folder_id.strip()
    clean_query = query.strip()

    if clean_folder_id:
      endpoint = f"/api/v6/globaltreenodes/folder/{clean_folder_id}"
      params: dict[str, Any] = {"limit": clamped_limit}
    else:
      endpoint = "/api/v6/documents"
      params = {
          "limit": clamped_limit,
          "sortColumn": "modifiedAt",
          "sortOrder": "desc",
      }
      if clean_query:
        params["q"] = clean_query
    if eff_offset > 0:
      params["offset"] = eff_offset

    res = client.request("GET", endpoint, query_params=params)
    items = res.get("items", []) if isinstance(res, dict) else []

    docs = []
    for item in items:
      if not isinstance(item, Mapping):
        continue
      doc_id = str(item.get("id") or "")
      def_ws = (item.get("defaultWorkspace") or {}).get("id", "")
      docs.append({
          "did": doc_id,
          "name": item.get("name", ""),
          "default_workspace_id": def_ws,
          "resource_type": item.get("resourceType", "document"),
          "trash": bool(item.get("trash", False)),
          "ui_url": (
              f"{client.base_url}/documents/{doc_id}/w/{def_ws}"
              if doc_id and def_ws
              else ""
          ),
      })

    next_offset: int | None = None
    if isinstance(res, dict) and res.get("next"):
      next_qs = urllib.parse.parse_qs(
          urllib.parse.urlsplit(str(res["next"])).query
      )
      next_off_vals = next_qs.get("offset")
      if next_off_vals and next_off_vals[0].isdigit():
        next_offset = int(next_off_vals[0])
      else:
        next_offset = eff_offset + len(items)
    elif (
        isinstance(res, dict)
        and "next" not in res
        and len(items) >= clamped_limit
    ):
      next_offset = eff_offset + len(items)

    out: dict[str, Any] = {
        "status": "ok",
        "mode": "folder_listing" if clean_folder_id else "document_search",
        "count": len(docs),
        "limit": clamped_limit,
        "offset": eff_offset,
        "next_offset": next_offset,
        "documents": docs,
        **self._quota_meta(),
    }
    if raw_limit != clamped_limit:
      out["clamped_from"] = raw_limit
    return out

  def onshape_create_or_open_document(
      self,
      action: str = "open",
      url: str = "",
      name: str = "",
      folder_id: str = "",
      element_type: str = "",
      branch_name: str = "DEV",
      did: str = "",
      wvmid: str = "",
      element_name: str = "",
      wvm: str = "",
  ) -> dict[str, Any]:
    """Opens an Onshape URL, creates a document/tab, or branches a DEV workspace.

    Args:
      action: One of `'open'`, `'create_document'`, `'create_element'`, or
        `'branch_workspace'`.
      url: Full Onshape URL when `action='open'` (or target document context).
      name: Name for the new document or tab (`element_type`).
      folder_id: Optional destination folder ID for `create_document` (defaults
        to GDM Scrapyard when on `cad.onshape.com` and omitted).
      element_type: Tab kind for `create_element`: `'partstudio'`, `'assembly'`,
        `'variablestudio'`, or `'featurestudio'`.
      branch_name: Workspace name for `branch_workspace` (default `'DEV'`).
      did: Optional document ID override.
      wvmid: Optional workspace, version, or microversion ID override.
      element_name: Optional alias for `name` when creating a tab or document
        (used when `name` is omitted).
      wvm: Optional version context: `'w'` (Workspace), `'v'` (Version), or
        `'m'` (Microversion). Defaults to `'w'` or active session context when
        omitted.

    Returns:
      Active document/workspace/element identifiers and clickable `ui_url`.
    """
    act = (action or "open").strip().lower()
    norm_wvm = _normalize_wvm(wvm)
    if act in ("create_element", "branch_workspace") and norm_wvm in ("v", "m"):
      raise ValueError(
          f"Write operations require a Workspace ('w'), got {norm_wvm!r}. "
          "Open a writable workspace URL or branch a DEV workspace first."
      )
    eff_name = (name or "").strip() or (element_name or "").strip()
    client = self._ensure_client()

    if act == "open":
      prev_did = self.active_did
      prev_wvm = self.active_wvm
      prev_wvmid = self.active_wvmid
      base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
          url=url, did=did, wvm=norm_wvm, wvmid=wvmid, require_eid=False
      )
      url_has_eid = bool(
          (url or "").strip() and parse_onshape_url(url).get("eid")
      )
      elements = client.request(
          "GET",
          f"/api/v6/documents/d/{r_did}/{r_wvm}/{r_wvmid}/elements",
          base_url_override=base,
      )
      elem_list = elements if isinstance(elements, list) else []
      self.active_base_url = base
      self.active_did = r_did
      self.active_wvm = r_wvm
      self.active_wvmid = r_wvmid
      elem_ids = {str(el.get("id") or "") for el in elem_list}
      context_changed = (
          r_did != prev_did or r_wvm != prev_wvm or r_wvmid != prev_wvmid
      )
      if not url_has_eid and (
          not r_eid or context_changed or r_eid not in elem_ids
      ):
        r_eid = str(elem_list[0].get("id") or "") if elem_list else ""
        self.active_eid = r_eid
      matched_type = ""
      for el in elem_list:
        if str(el.get("id") or "") == r_eid:
          matched_type = str(el.get("elementType") or el.get("type") or "")
          break
      self.active_element_type = matched_type
      return {
          "status": "ok",
          "action": "open",
          "base_url": base,
          "did": r_did,
          "wvm": r_wvm,
          "wvmid": r_wvmid,
          "eid": r_eid,
          "element_type": matched_type,
          "elements_count": len(elem_list),
          "ui_url": f"{base}/documents/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
          **self._quota_meta(),
      }

    if act == "create_document":
      doc_name = eff_name or f"GemCAD_Design_{int(time.time())}"
      body: dict[str, Any] = {"name": doc_name}
      eff_folder = folder_id.strip()
      if (
          not eff_folder
          and not _is_external_mode()
          and GDM_SCRAPYARD_FOLDER_ID
          and "cad.onshape.com" in client.base_url.lower()
      ):
        eff_folder = GDM_SCRAPYARD_FOLDER_ID
      if eff_folder:
        body["parentId"] = eff_folder
      created = client.request("POST", "/api/v6/documents", body=body)
      r_did = str(created.get("id") or "")
      r_wid = str((created.get("defaultWorkspace") or {}).get("id") or "")
      elements = client.request(
          "GET", f"/api/v6/documents/d/{r_did}/w/{r_wid}/elements"
      )
      r_eid = ""
      if isinstance(elements, list) and elements:
        r_eid = str(elements[0].get("id") or "")
      self.active_base_url = client.base_url
      self.active_did = r_did
      self.active_wvm = "w"
      self.active_wvmid = r_wid
      self.active_eid = r_eid
      self.active_element_type = "PARTSTUDIO"
      return {
          "status": "ok",
          "action": "create_document",
          "base_url": client.base_url,
          "did": r_did,
          "wvm": "w",
          "wvmid": r_wid,
          "eid": r_eid,
          "folder_id": eff_folder,
          "ui_url": f"{client.base_url}/documents/{r_did}/w/{r_wid}/e/{r_eid}",
          **self._quota_meta(),
      }

    if act == "create_element":
      base, r_did, _, r_wid, _ = self._resolve_target(
          url=url,
          did=did,
          wvm=norm_wvm,
          wvmid=wvmid,
          require_eid=False,
          require_workspace=True,
      )
      raw_kind = (element_type or "partstudio").strip().lower()
      kind = raw_kind.replace("_", "").replace("-", "").replace(" ", "")
      tab_name = eff_name or f"GemCAD_{kind}"
      endpoint_map = {
          "partstudio": f"/api/v6/partstudios/d/{r_did}/w/{r_wid}",
          "assembly": f"/api/v6/assemblies/d/{r_did}/w/{r_wid}",
          "variablestudio": f"/api/v6/variables/d/{r_did}/w/{r_wid}/variablestudio",
          "featurestudio": f"/api/v6/featurestudios/d/{r_did}/w/{r_wid}",
      }
      if kind not in endpoint_map:
        raise ValueError(
            f"Unsupported element_type {element_type!r}. Choose one of: "
            f"{sorted(endpoint_map.keys())}"
        )
      created_el = client.request(
          "POST",
          endpoint_map[kind],
          body={"name": tab_name},
          base_url_override=base,
      )
      new_eid = str(created_el.get("id") or "")
      self.active_base_url = base
      self.active_did = r_did
      self.active_wvm = "w"
      self.active_wvmid = r_wid
      self.active_eid = new_eid
      self.active_element_type = kind.upper()
      return {
          "status": "ok",
          "action": "create_element",
          "element_type": kind,
          "name": tab_name,
          "did": r_did,
          "wvm": "w",
          "wvmid": r_wid,
          "eid": new_eid,
          "ui_url": f"{base}/documents/{r_did}/w/{r_wid}/e/{new_eid}",
          **self._quota_meta(),
      }

    if act == "branch_workspace":
      prev_did = self.active_did
      prev_eid = self.active_eid
      base, r_did, _, r_wid, _ = self._resolve_target(
          url=url,
          did=did,
          wvm=norm_wvm,
          wvmid=wvmid,
          require_eid=False,
          require_workspace=True,
      )
      url_has_eid = bool(
          (url or "").strip() and parse_onshape_url(url).get("eid")
      )
      ws = client.request(
          "POST",
          f"/api/v6/documents/d/{r_did}/workspaces",
          body={"name": branch_name.strip() or "DEV", "workspaceId": r_wid},
          base_url_override=base,
      )
      new_wid = str(ws.get("id") or "")
      self.active_base_url = base
      self.active_did = r_did
      self.active_wvm = "w"
      self.active_wvmid = new_wid
      if r_did != prev_did and not url_has_eid:
        self.active_eid = ""
      if r_did != prev_did or self.active_eid != prev_eid:
        self.active_element_type = ""
      return {
          "status": "ok",
          "action": "branch_workspace",
          "did": r_did,
          "wvm": "w",
          "wvmid": new_wid,
          "branch_name": ws.get("name", branch_name),
          "ui_url": f"{base}/documents/{r_did}/w/{new_wid}",
          **self._quota_meta(),
      }

    raise ValueError(
        f"Unknown action {act!r}. Choose: open, create_document, "
        "create_element, branch_workspace."
    )

  def onshape_manage_variables(
      self,
      action: str = "get",
      variables_json: str = "[]",
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      merge: bool = True,
      auto_insert: bool = False,
      target_eid: str = "",
      variable_studio_eid: str = "",
  ) -> dict[str, Any]:
    """Reads, merges/sets, or links Variable Studio variables in Onshape.

    `action='get'` works on both Variable Studios and Part Studios.
    `action='set'` calls Onshape's `POST /api/v6/variables/.../variables`
    endpoint, which ONLY supports Variable Studio elements
    (`elementType == 'VARIABLESTUDIO'`, not Part Studio tabs). When `merge=True`
    (default), existing variables in the Variable Studio are fetched first and
    preserved so adding or editing one variable never wipes the rest of the
    table. Pass `merge=False` to explicitly replace all variables.
    `action='link_studio'` either links a Variable Studio into a specific target
    Part Studio / Assembly (`target_eid`) via `/variablestudioreferences` or
    enables document-wide automatic insertion via `/variablestudioscope`.

    Args:
      action: `'get'`, `'set'`, or `'link_studio'`.
      variables_json: JSON array of variable specs when `action='set'`, e.g.
        `[{"name": "wall_t", "type": "LENGTH", "expression": "3 mm",
        "description": "Housing wall thickness"}]`.
      url: Optional Onshape tab URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional Variable Studio element ID (for `'set'`, `'get'`, and
        `'link_studio'`) or Part Studio element ID (for `'get'`).
      merge: When True (default), merges incoming variables/references with
        existing entries instead of overwriting them.
      auto_insert: When True, sets `isAutomaticallyInserted=True` on the
        Variable Studio scope so every Part Studio & Assembly in the document
        can reference its `#variables` automatically.
      target_eid: Optional target Part Studio or Assembly element ID when
        `action='link_studio'` links a Variable Studio to one specific tab.
      variable_studio_eid: Optional explicit Variable Studio element ID for
        `action='link_studio'` (defaults to resolved `eid`).

    Returns:
      Variable table entries, update summary, or studio linking confirmation.
    """
    client = self._ensure_client()
    act = (action or "get").strip().lower()
    vs_eid_arg = variable_studio_eid.strip()
    tgt_eid_arg = target_eid.strip()
    need_eid = act != "link_studio" or not vs_eid_arg
    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url,
        did=did,
        wvm=wvm,
        wvmid=wvmid,
        eid=eid,
        require_eid=need_eid,
        require_workspace=(act in ("set", "link_studio")),
    )
    if act == "get":
      res = client.request(
          "GET",
          f"/api/v6/variables/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/variables",
          query_params={"includeValuesAndDescription": "true"},
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": "get",
          "did": r_did,
          "wvmid": r_wvmid,
          "eid": r_eid,
          "variable_tables": res,
          **self._quota_meta(),
      }
    if act == "set":
      raw_vars = json.loads(variables_json) if variables_json.strip() else []
      if not isinstance(raw_vars, list) or not raw_vars:
        raise ValueError("variables_json must be a non-empty JSON list.")
      normalized: list[dict[str, Any]] = []
      for var in raw_vars:
        item = dict(var)
        if "expression" not in item and "value" in item:
          item["expression"] = item.pop("value")
        item.setdefault("type", "LENGTH")
        normalized.append(item)

      existing_by_name: dict[str, dict[str, Any]] = {}
      existing_order: list[str] = []
      referenced_studio_var_names: set[str] = set()
      existing_get_failed = False
      if merge:
        try:
          existing_tables = client.request(
              "GET",
              f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{r_eid}/variables",
              query_params={"includeValuesAndDescription": "true"},
              base_url_override=base,
          )
          if isinstance(existing_tables, list):
            for tbl in existing_tables:
              if not isinstance(tbl, Mapping):
                continue
              if tbl.get("variableStudioReference"):
                for ref_var in tbl.get("variables") or ():
                  if isinstance(ref_var, Mapping) and ref_var.get("name"):
                    referenced_studio_var_names.add(str(ref_var["name"]))
                continue
              for ev in tbl.get("variables") or ():
                if not isinstance(ev, Mapping) or not ev.get("name"):
                  continue
                ename = str(ev["name"])
                entry: dict[str, Any] = {
                    "name": ename,
                    "type": str(ev.get("type") or "LENGTH"),
                    "expression": str(ev.get("expression") or ""),
                }
                if ev.get("description"):
                  entry["description"] = str(ev["description"])
                if ename not in existing_by_name:
                  existing_order.append(ename)
                existing_by_name[ename] = entry
        except OnshapeApiError:
          # Fall through to POST so Onshape's canonical 404 Variable Studio
          # remediation message is raised if `r_eid` is a Part Studio.
          existing_by_name = {}
          existing_order = []
          referenced_studio_var_names = set()
          existing_get_failed = True

      updated_names: list[str] = []
      added_names: list[str] = []
      if merge and existing_by_name:
        merged_map = dict(existing_by_name)
        merged_order = list(existing_order)
        incoming_names: set[str] = set()
        for item in normalized:
          vname = str(item.get("name") or "")
          if vname in merged_map:
            prev = merged_map[vname]
            merged_entry = dict(item)
            if "description" not in merged_entry and prev.get("description"):
              merged_entry["description"] = prev["description"]
            merged_map[vname] = merged_entry
            if vname not in updated_names:
              updated_names.append(vname)
          else:
            merged_map[vname] = item
            merged_order.append(vname)
            added_names.append(vname)
          incoming_names.add(vname)
        payload_vars = [merged_map[n] for n in merged_order]
        preserved_count = sum(
            1 for n in existing_order if n not in incoming_names
        )
      else:
        payload_vars = normalized
        added_names = [str(item.get("name") or "") for item in normalized]
        preserved_count = 0

      (
          ordered_payload_vars,
          was_reordered,
          missing_refs_by_var,
          cycle_path,
      ) = _order_and_validate_variable_studio_payload(
          payload_vars,
          external_var_names=frozenset(referenced_studio_var_names),
      )

      if cycle_path:
        return {
            "status": "error",
            "action": "set",
            "error_code": "variable_dependency_cycle",
            "error": (
                "Cannot update Variable Studio: cyclic `#variable` dependency"
                f" detected ({' -> '.join(cycle_path)})."
            ),
            "dependency_cycle": cycle_path,
            "missing_variable_references": missing_refs_by_var,
            "remediation": [
                (
                    "Break the circular `#variable` reference by replacing at"
                    " least one expression in the cycle with a constant or"
                    " independent base variable."
                ),
            ],
            **self._quota_meta(),
        }

      if missing_refs_by_var and not existing_get_failed:
        all_missing_set: set[str] = set()
        for missing_list in missing_refs_by_var.values():
          all_missing_set.update(missing_list)
        all_missing = sorted(all_missing_set)
        defined_vars = sorted(
            {
                str(item.get("name") or "").strip()
                for item in ordered_payload_vars
                if str(item.get("name") or "").strip()
            }
            | referenced_studio_var_names
        )
        detail_parts = [
            f"{vname} -> {', '.join('#' + r for r in refs)}"
            for vname, refs in missing_refs_by_var.items()
        ]
        return {
            "status": "error",
            "action": "set",
            "error_code": "missing_variable_references",
            "error": (
                "Cannot update Variable Studio: variable expression(s)"
                " reference undefined `#variable` name(s): "
                f"{'; '.join(detail_parts)}."
            ),
            "missing_variable_references": missing_refs_by_var,
            "undefined_variables": all_missing,
            "defined_variables": defined_vars,
            "remediation": [
                (
                    "Define every referenced `#variable` in the same"
                    " `variables_json` batch (variables are auto-sorted"
                    " topologically before POST) or ensure it already exists in"
                    " the Variable Studio with `merge=True`."
                ),
                (
                    "Verify exact case-sensitive spelling of each `#variable`"
                    " name."
                ),
            ],
            **self._quota_meta(),
        }

      try:
        res = client.request(
            "POST",
            f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{r_eid}/variables",
            body=ordered_payload_vars,
            base_url_override=base,
        )
      except OnshapeApiError as err:
        if err.status_code == 404:
          raise OnshapeApiError(
              f"Onshape API Error (404) on POST /api/v6/variables/.../e/{r_eid}"
              "/variables: Onshape's POST /variables endpoint ONLY supports"
              " Variable Studio elements (elementType == 'VARIABLESTUDIO'),"
              f" not Part Studio elements (eid={r_eid!r}). Choose one of two"
              " valid options: (1) create or open a Variable Studio via"
              " `onshape_create_or_open_document(action='create_element',"
              " element_type='variable_studio')` and pass its Variable Studio"
              " `eid` to `onshape_manage_variables(action='set', ...)`; OR"
              " (2) define inline Part Studio variables via"
              f" `onshape_create_native_features`. Original error: {err}",
              status_code=err.status_code,
              body=err.body,
          ) from err
        if err.status_code == 400:
          return {
              "status": "error",
              "action": "set",
              "error_code": "bad_variable_expression",
              "error": (
                  "Onshape rejected Variable Studio update (HTTP 400). Verify"
                  " units (e.g. `10 mm`, `45 deg`), expression syntax, and"
                  f" `#variable` references. Original error: {err}"
              ),
              "missing_variable_references": missing_refs_by_var,
              "dependency_cycle": cycle_path,
              "submitted_order": [
                  str(v.get("name") or "") for v in ordered_payload_vars
              ],
              "remediation": [
                  (
                      "Ensure LENGTH/ANGLE variables evaluate to matching units"
                      " (e.g., `(#a + #b) / 2` where `#a` and `#b` are LENGTH)."
                  ),
                  (
                      "Verify every `#variable` referenced in an expression is"
                      " defined in this Variable Studio or a linked Variable"
                      " Studio."
                  ),
              ],
              **self._quota_meta(),
          }
        raise

      scope_res: Any = None
      if auto_insert:
        scope_res = client.request(
            "POST",
            f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{r_eid}/"
            "variablestudioscope",
            body={"isAutomaticallyInserted": True},
            base_url_override=base,
        )

      out: dict[str, Any] = {
          "status": "ok",
          "action": "set",
          "merged": bool(merge),
          "variables_written": len(ordered_payload_vars),
          "existing_preserved": preserved_count,
          "updated_names": updated_names,
          "added_names": added_names,
          "reordered_for_dependencies": was_reordered,
          "written_order": [
              str(v.get("name") or "") for v in ordered_payload_vars
          ],
          "response": res,
          **self._quota_meta(),
      }
      if auto_insert:
        out["auto_insert"] = True
        out["scope_response"] = scope_res
      return out

    if act == "link_studio":
      vs_eid = vs_eid_arg or r_eid
      tgt_eid = tgt_eid_arg
      if not vs_eid:
        raise ValueError(
            "Missing Variable Studio element ID (`eid` or"
            " `variable_studio_eid`) for action='link_studio'."
        )

      def _sanitize_vs_ref(raw_ref: Mapping[str, Any]) -> dict[str, Any]:
        # Onshape POST /variablestudioreferences rejects entries that include
        # both entireVariableStudio and variableNames even though GET returns
        # both keys, and rejects empty referenceId strings with HTTP 500.
        cleaned: dict[str, Any] = {
            "variableStudioElementId": str(
                raw_ref.get("variableStudioElementId")
                or raw_ref.get("elementId")
                or ""
            ),
        }
        ref_id = str(raw_ref.get("referenceId") or "").strip()
        if ref_id:
          cleaned["referenceId"] = ref_id
        ver_id = raw_ref.get("variableStudioReferenceVersionId") or raw_ref.get(
            "versionId"
        )
        if ver_id:
          cleaned["variableStudioReferenceVersionId"] = str(ver_id)
        var_names = [
            str(v) for v in raw_ref.get("variableNames") or [] if str(v).strip()
        ]
        if var_names and not raw_ref.get("entireVariableStudio"):
          cleaned["variableNames"] = var_names
        else:
          cleaned["entireVariableStudio"] = True
        return cleaned

      link_out: dict[str, Any] = {
          "status": "ok",
          "action": "link_studio",
          "did": r_did,
          "wvmid": r_wvmid,
          "variable_studio_eid": vs_eid,
      }
      if tgt_eid:
        refs: list[dict[str, Any]] = []
        if merge:
          try:
            cur_refs = client.request(
                "GET",
                f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{tgt_eid}/"
                "variablestudioreferences",
                base_url_override=base,
            )
            if isinstance(cur_refs, Mapping) and isinstance(
                cur_refs.get("references"), list
            ):
              refs = [
                  _sanitize_vs_ref(r)
                  for r in cur_refs["references"]
                  if isinstance(r, Mapping)
              ]
          except OnshapeApiError:
            refs = []
        already = any(
            str(r.get("variableStudioElementId") or r.get("elementId") or "")
            == vs_eid
            for r in refs
        )
        if not already:
          refs.append({
              "variableStudioElementId": vs_eid,
              "entireVariableStudio": True,
          })
        try:
          ref_res = client.request(
              "POST",
              f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{tgt_eid}/"
              "variablestudioreferences",
              body={"references": refs},
              base_url_override=base,
          )
        except OnshapeApiError as err:
          if err.status_code in (400, 500) and not err.remediation:
            raise OnshapeApiError(
                f"{err} (POST variablestudioreferences"
                f" target_eid={tgt_eid!r}, variable_studio_eid={vs_eid!r})",
                status_code=err.status_code,
                body=err.body,
                error_code=err.error_code or "onshape_link_studio_failed",
                needs_setup=err.needs_setup,
                remediation=(
                    "Onshape rejected linking the Variable Studio into"
                    f" target_eid={tgt_eid!r}. Verify target_eid is a valid"
                    " Part Studio or Assembly element ID in the same"
                    " document/workspace (not the Variable Studio itself), or"
                    " call onshape_manage_variables(action='link_studio', ...,"
                    " auto_insert=True) without target_eid to enable automatic"
                    " Variable Studio insertion across the document."
                ),
                api_error_details=err.api_error_details,
            ) from err
          raise
        link_out["target_eid"] = tgt_eid
        link_out["references_count"] = len(refs)
        link_out["references_response"] = ref_res
      if not tgt_eid or auto_insert:
        scope_res = client.request(
            "POST",
            f"/api/v6/variables/d/{r_did}/w/{r_wvmid}/e/{vs_eid}/"
            "variablestudioscope",
            body={"isAutomaticallyInserted": True},
            base_url_override=base,
        )
        link_out["auto_insert"] = True
        link_out["scope_response"] = scope_res
      link_out.update(self._quota_meta())
      return link_out

    raise ValueError(
        f"Unsupported action {act!r}; expected 'get', 'set', or 'link_studio'."
    )

  def onshape_create_native_features(
      self,
      features_json: str,
      url: str = "",
      did: str = "",
      wvmid: str = "",
      eid: str = "",
      verify_status: bool = True,
  ) -> dict[str, Any]:
    """Creates native human-editable Onshape features in a Part Studio.

    Supports sequential creation of `sketch` (`BTMSketch-151` with lines,
    circles, arcs, rectangles, Origin, and `WELL_DEFINED` constraints),
    `derived` (`importDerived`), `cplane`, `extrude`, `revolve`, `fillet`,
    `chamfer`, `shell`, `mate_connector`, `delete_feature`, and
    `suppress_feature`. Later items in the batch can reference earlier created
    feature IDs via `$<alias>` placeholders (e.g. `"sketch_fid": "$base_sk"`).

    Args:
      features_json: JSON list (or single object) of feature specs.
      url: Optional Part Studio URL.
      did: Optional document ID.
      wvmid: Optional workspace ID.
      eid: Optional Part Studio element ID.
      verify_status: If True, checks `/features` status after creation.

    Returns:
      Created feature IDs, alias map, and feature-tree regeneration status.
    """
    client = self._ensure_client()
    base, r_did, _, r_wid, r_eid = self._resolve_target(
        url=url, did=did, wvm="w", wvmid=wvmid, eid=eid, require_workspace=True
    )
    parsed_specs = json.loads(features_json)
    specs = parsed_specs if isinstance(parsed_specs, list) else [parsed_specs]
    alias_to_fid: dict[str, str] = {}
    created: list[dict[str, Any]] = []

    def _resolve_ref(val: str) -> str:
      s = str(val or "").strip()
      if s.startswith("$") and s[1:] in alias_to_fid:
        return alias_to_fid[s[1:]]
      return s

    for idx, raw_spec in enumerate(specs):
      spec = dict(raw_spec)
      ftype = str(spec.get("type") or "").strip().lower()
      fname = str(spec.get("name") or f"Feature_{idx + 1}")
      alias = str(spec.get("alias") or "")

      try:
        if ftype == "delete_feature":
          target_fid = _resolve_ref(str(spec.get("feature_id") or ""))
          if not target_fid:
            raise ValueError("delete_feature requires `feature_id`.")
          del_res = client.request(
              "DELETE",
              f"/api/v6/partstudios/d/{r_did}/w/{r_wid}/e/{r_eid}/features/"
              f"featureid/{target_fid}",
              base_url_override=base,
          )
          del_state = "OK"
          if isinstance(del_res, Mapping):
            raw_state = (del_res.get("featureState") or {}).get("featureStatus")
            del_state = str(raw_state or "OK")
          created.append({
              "type": ftype,
              "name": fname,
              "deleted_feature_id": target_fid,
              "feature_id": target_fid,
              "feature_status": del_state,
          })
          continue

        if ftype == "sketch":
          plane = spec.get("plane_fid") or spec.get("plane") or "Top"
          if isinstance(plane, str):
            p_ref = _resolve_ref(plane)
            plane_query = (
                _q_default_plane(p_ref)
                if p_ref in DEFAULT_PLANES
                else _q_created_by(p_ref, "FACE")
            )
          else:
            plane_query = plane
          entities: list[dict[str, Any]] = []
          constraints: list[dict[str, Any]] = []
          for ent_spec in spec.get("entities") or ():
            entities.extend(_build_sketch_entity(ent_spec))
            if str(ent_spec.get("type") or "").strip().lower() == "rectangle":
              constraints.extend(_auto_rect_constraints(ent_spec))
          for con_spec in spec.get("constraints") or ():
            constraints.append(_build_sketch_constraint(con_spec))
          payload: dict[str, Any] = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMSketch-151",
                  "featureType": "newSketch",
                  "name": fname,
                  "parameters": [{
                      "btType": "BTMParameterQueryList-148",
                      "parameterId": "sketchPlane",
                      "queries": [plane_query],
                  }],
                  "entities": entities,
                  "constraints": constraints,
              },
          }
        elif ftype == "cplane":
          parent = _resolve_ref(str(spec.get("parent_plane") or "Top"))
          parent_q = (
              _q_default_plane(parent)
              if parent in DEFAULT_PLANES
              else _q_created_by(parent, "FACE")
          )
          offset_mm = float(spec.get("offset_mm", 10.0))
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "cPlane",
                  "name": fname,
                  "parameters": [
                      {
                          "btType": "BTMParameterQueryList-148",
                          "parameterId": "entities",
                          "queries": [parent_q],
                      },
                      {
                          "btType": "BTMParameterEnum-145",
                          "enumName": "CPlaneType",
                          "parameterId": "cplaneType",
                          "value": "OFFSET",
                      },
                      {
                          "btType": "BTMParameterQuantity-147",
                          "expression": _normalize_length_expr(
                              spec.get("offset_expr"),
                              default=f"{abs(offset_mm):.6f} mm",
                          ),
                          "parameterId": "offset",
                      },
                      {
                          "btType": "BTMParameterBoolean-144",
                          "parameterId": "oppositeDirection",
                          "value": bool(
                              spec.get("opposite_direction", offset_mm < 0)
                          ),
                      },
                  ],
              },
          }
        elif ftype == "derived":
          src_eid = str(spec["src_eid"])
          src_mv = str(spec["src_microversion"])
          src_fids = [str(f) for f in spec.get("src_feature_ids") or ()]
          queries = [
              {
                  "btType": "BTMIndividualQuery-138",
                  "deterministicIds": [],
                  "queryStatement": None,
                  "queryString": f'query = qCreatedBy(makeId("{fid}"));',
              }
              for fid in src_fids
          ]
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "importDerived",
                  "name": fname,
                  "parameters": [
                      {
                          "btType": "BTMParameterBoolean-144",
                          "parameterId": "newUI",
                          "value": True,
                      },
                      {
                          "btType": "BTMParameterReferencePartStudio-3302",
                          "parameterId": "partStudio",
                          "namespace": f"e{src_eid}::m{src_mv}",
                          "partIdentity": {
                              "btType": "BTPSOIdentity-2741",
                              "theId": "",
                          },
                          "configuration": [],
                          "partQuery": {
                              "btType": "BTMParameterQueryList-148",
                              "parameterId": "partQuery",
                              "queries": queries,
                          },
                      },
                      {
                          "btType": "BTMParameterEnum-145",
                          "enumName": "DerivedPlacementType",
                          "parameterId": "placement",
                          "value": "AT_ORIGIN",
                      },
                      {
                          "btType": "BTMParameterQueryList-148",
                          "parameterId": "parts",
                          "queries": queries,
                      },
                  ],
              },
          }
        elif ftype == "extrude":
          sk_fid = _resolve_ref(str(spec["sketch_fid"]))
          op_type = str(spec.get("operation_type") or "NEW").upper()
          end_bound = (
              str(spec.get("end_bound") or spec.get("endBound") or "BLIND")
              .strip()
              .upper()
          )
          raw_depth = _first_present(spec, ("depth_expr", "depth", "depth_mm"))
          params: list[dict[str, Any]] = [
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "ExtendedToolBodyType",
                  "parameterId": "bodyType",
                  "value": "SOLID",
              },
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "NewBodyOperationType",
                  "parameterId": "operationType",
                  "value": op_type,
              },
              {
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "entities",
                  "queries": [_q_created_by(sk_fid, "FACE")],
              },
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "BoundingType",
                  "parameterId": "endBound",
                  "value": end_bound,
              },
          ]
          if end_bound not in _NON_BLIND_EXTRUDE_BOUNDS:
            params.append({
                "btType": "BTMParameterQuantity-147",
                "expression": _normalize_length_expr(
                    raw_depth, default="10 mm"
                ),
                "parameterId": "depth",
            })
          params.extend([
              {
                  "btType": "BTMParameterBoolean-144",
                  "parameterId": "symmetric",
                  "value": bool(spec.get("symmetric", False)),
              },
              {
                  "btType": "BTMParameterBoolean-144",
                  "parameterId": "oppositeDirection",
                  "value": bool(spec.get("opposite_direction", False)),
              },
          ])
          if op_type in ("ADD", "REMOVE"):
            scope_fids = [
                _resolve_ref(s) for s in spec.get("boolean_scope_fids") or ()
            ]
            if scope_fids:
              params.extend([
                  {
                      "btType": "BTMParameterBoolean-144",
                      "parameterId": "defaultScope",
                      "value": False,
                  },
                  {
                      "btType": "BTMParameterQueryList-148",
                      "parameterId": "booleanScope",
                      "queries": [_q_created_by(f, "BODY") for f in scope_fids],
                  },
              ])
            else:
              params.append({
                  "btType": "BTMParameterBoolean-144",
                  "parameterId": "defaultScope",
                  "value": True,
              })
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "extrude",
                  "name": fname,
                  "parameters": params,
              },
          }
        elif ftype == "revolve":
          sk_fid = _resolve_ref(str(spec["sketch_fid"]))
          op_type = str(spec.get("operation_type") or "NEW").upper()
          axis_q = spec.get("axis_query") or _q_created_by(
              _resolve_ref(str(spec.get("axis_fid") or sk_fid)), "EDGE"
          )
          full_rev = bool(spec.get("full_revolve", True))
          params = [
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "ExtendedToolBodyType",
                  "parameterId": "bodyType",
                  "value": "SOLID",
              },
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "NewBodyOperationType",
                  "parameterId": "operationType",
                  "value": op_type,
              },
              {
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "entities",
                  "queries": [_q_created_by(sk_fid, "FACE")],
              },
              {
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "axis",
                  "queries": [axis_q],
              },
              {
                  "btType": "BTMParameterBoolean-144",
                  "parameterId": "fullRevolve",
                  "value": full_rev,
              },
          ]
          if not full_rev:
            params.append({
                "btType": "BTMParameterQuantity-147",
                "expression": str(spec.get("angle_expr") or "180 deg"),
                "parameterId": "angle",
            })
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "revolve",
                  "name": fname,
                  "parameters": params,
              },
          }
        elif ftype in ("fillet", "chamfer"):
          target_ids = list(spec.get("deterministic_ids") or ())
          src_fid = _resolve_ref(str(spec.get("source_fid") or ""))
          if target_ids:
            ent_queries = [{
                "btType": "BTMIndividualQuery-138",
                "deterministicIds": target_ids,
            }]
          elif src_fid:
            ent_queries = [_q_created_by(src_fid, "EDGE")]
          else:
            raise ValueError(
                f"{ftype} requires `deterministic_ids` or `source_fid`."
            )
          qty_param = "radius" if ftype == "fillet" else "width"
          raw_qty = _first_present(
              spec,
              (
                  "radius_expr",
                  "radius",
                  "radius_mm",
                  "width_expr",
                  "width",
                  "width_mm",
                  "distance_expr",
                  "distance_mm",
              ),
          )
          qty_expr = _normalize_length_expr(raw_qty, default="2 mm")
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": ftype,
                  "name": fname,
                  "parameters": [
                      {
                          "btType": "BTMParameterQueryList-148",
                          "parameterId": "entities",
                          "queries": ent_queries,
                      },
                      {
                          "btType": "BTMParameterQuantity-147",
                          "expression": qty_expr,
                          "parameterId": qty_param,
                      },
                  ],
              },
          }
        elif ftype == "shell":
          face_ids = list(spec.get("face_ids") or ())
          raw_th = _first_present(
              spec, ("thickness_expr", "thickness", "thickness_mm")
          )
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "shell",
                  "name": fname,
                  "parameters": [
                      {
                          "btType": "BTMParameterQueryList-148",
                          "parameterId": "entities",
                          "queries": [{
                              "btType": "BTMIndividualQuery-138",
                              "deterministicIds": face_ids,
                          }],
                      },
                      {
                          "btType": "BTMParameterQuantity-147",
                          "expression": _normalize_length_expr(
                              raw_th, default="2 mm"
                          ),
                          "parameterId": "thickness",
                      },
                      {
                          "btType": "BTMParameterBoolean-144",
                          "parameterId": "isHollow",
                          "value": not bool(face_ids),
                      },
                  ],
              },
          }
        elif ftype == "mate_connector":

          def _normalize_mc_queries(
              raw_val: Any, *, default_ids: Sequence[str] = ()
          ) -> list[dict[str, Any]]:
            if not raw_val:
              if default_ids:
                return [{
                    "btType": "BTMIndividualQuery-138",
                    "deterministicIds": list(default_ids),
                }]
              return []
            if isinstance(raw_val, Mapping):
              return [dict(raw_val)]
            if isinstance(raw_val, str):
              return [{
                  "btType": "BTMIndividualQuery-138",
                  "deterministicIds": [_resolve_ref(raw_val)],
              }]
            if isinstance(raw_val, (list, tuple)):
              out_qs: list[dict[str, Any]] = []
              str_ids: list[str] = []
              for item in raw_val:
                if isinstance(item, Mapping):
                  if str_ids:
                    out_qs.append({
                        "btType": "BTMIndividualQuery-138",
                        "deterministicIds": str_ids,
                    })
                    str_ids = []
                  out_qs.append(dict(item))
                elif isinstance(item, str) and item.strip():
                  str_ids.append(_resolve_ref(item))
              if str_ids:
                out_qs.append({
                    "btType": "BTMIndividualQuery-138",
                    "deterministicIds": str_ids,
                })
              if out_qs:
                return out_qs
            if default_ids:
              return [{
                  "btType": "BTMIndividualQuery-138",
                  "deterministicIds": list(default_ids),
              }]
            return []

          origin_qs = _normalize_mc_queries(
              spec.get("origin_query"), default_ids=("IB",)
          )
          origin_type = (
              str(spec.get("origin_type") or "ON_ENTITY").strip() or "ON_ENTITY"
          )
          tx = float(spec.get("tx_mm", 0.0))
          ty = float(spec.get("ty_mm", 0.0))
          tz = float(spec.get("tz_mm", 0.0))
          rz = float(spec.get("rot_z_deg", 0.0))
          mc_params: list[dict[str, Any]] = [
              {
                  "btType": "BTMParameterEnum-145",
                  "enumName": "OriginCreationType",
                  "namespace": "",
                  "parameterId": "originType",
                  "value": origin_type,
              },
              {
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "originQuery",
                  "queries": origin_qs,
              },
              {
                  "btType": "BTMParameterBoolean-144",
                  "parameterId": "flipPrimary",
                  "value": bool(spec.get("flip_primary", False)),
              },
          ]
          ent_inf = str(spec.get("entity_inference_type") or "").strip()
          if ent_inf:
            mc_params.append({
                "btType": "BTMParameterEnum-145",
                "enumName": "EntityInferenceType",
                "namespace": "",
                "parameterId": "entityInferenceType",
                "value": ent_inf,
            })
          primary_axis_qs = _normalize_mc_queries(
              spec.get("primary_axis_query")
          )
          secondary_axis_qs = _normalize_mc_queries(
              spec.get("secondary_axis_query")
          )
          if bool(spec.get("realign")) or primary_axis_qs or secondary_axis_qs:
            mc_params.append({
                "btType": "BTMParameterBoolean-144",
                "parameterId": "realign",
                "value": True,
            })
            if primary_axis_qs:
              mc_params.append({
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "primaryAxisQuery",
                  "queries": primary_axis_qs,
              })
            if secondary_axis_qs:
              mc_params.append({
                  "btType": "BTMParameterQueryList-148",
                  "parameterId": "secondaryAxisQuery",
                  "queries": secondary_axis_qs,
              })
          owner_raw = spec.get("owner_part_query")
          if owner_raw is None:
            owner_raw = spec.get("owner_part_ids")
          if owner_raw is None:
            owner_raw = spec.get("owner_part_id")
          owner_qs = _normalize_mc_queries(owner_raw)
          if owner_qs:
            mc_params.append({
                "btType": "BTMParameterQueryList-148",
                "parameterId": "ownerPart",
                "queries": owner_qs,
            })
          if any(abs(v) > 1e-9 for v in (tx, ty, tz, rz)):
            mc_params.extend([
                {
                    "btType": "BTMParameterBoolean-144",
                    "parameterId": "transform",
                    "value": True,
                },
                {
                    "btType": "BTMParameterQuantity-147",
                    "parameterId": "translationX",
                    "expression": f"{tx:.6f} mm",
                },
                {
                    "btType": "BTMParameterQuantity-147",
                    "parameterId": "translationY",
                    "expression": f"{ty:.6f} mm",
                },
                {
                    "btType": "BTMParameterQuantity-147",
                    "parameterId": "translationZ",
                    "expression": f"{tz:.6f} mm",
                },
                {
                    "btType": "BTMParameterQuantity-147",
                    "parameterId": "rotation",
                    "expression": f"{rz:.6f} deg",
                },
            ])
          payload = {
              "btType": "BTFeatureDefinitionCall-1406",
              "feature": {
                  "btType": "BTMFeature-134",
                  "featureType": "mateConnector",
                  "name": fname,
                  "parameters": mc_params,
              },
          }
        else:
          raise ValueError(
              f"Unsupported native feature type {ftype!r}. Supported: sketch, "
              "cplane, derived, extrude, revolve, fillet, chamfer, shell, "
              "mate_connector, delete_feature."
          )

        res = client.request(
            "POST",
            f"/api/v6/partstudios/d/{r_did}/w/{r_wid}/e/{r_eid}/features",
            body=payload,
            base_url_override=base,
        )
        fid = str((res.get("feature") or {}).get("featureId") or "")
        fstate = (res.get("featureState") or {}).get("featureStatus", "OK")
        if alias and fid:
          alias_to_fid[alias] = fid
        created.append({
            "type": ftype,
            "name": fname,
            "alias": alias,
            "feature_id": fid,
            "feature_status": fstate,
        })
      except Exception as err:  # pylint: disable=broad-exception-caught
        rollback_fids = [
            str(c["feature_id"])
            for c in created
            if c.get("type") != "delete_feature" and c.get("feature_id")
        ]
        rollback_specs = [
            {"type": "delete_feature", "feature_id": fid}
            for fid in reversed(rollback_fids)
        ]
        if rollback_fids:
          rollback_hint = (
              f"{len(rollback_fids)} earlier feature(s) were already created in"
              " Onshape before this failure. Reuse their IDs from `alias_map` /"
              " `partial_created` to resume from the failed step without"
              " duplicating them, or pass `rollback_delete_specs` to"
              " `onshape_create_native_features` to roll them back in reverse"
              " order."
          )
        else:
          rollback_hint = "No features were created before this failure."
        return _attach_api_error_fields(
            {
                "status": "error",
                "error": str(err),
                "did": r_did,
                "wvmid": r_wid,
                "eid": r_eid,
                "failed_index": idx,
                "failed_feature_name": fname,
                "failed_feature_type": ftype,
                "partial_created": created,
                "created": created,
                "alias_map": alias_to_fid,
                "rollback_hint": rollback_hint,
                "rollback_delete_specs": rollback_specs,
                "ui_url": f"{base}/documents/{r_did}/w/{r_wid}/e/{r_eid}",
                **self._quota_meta(),
            },
            err,
        )

    feature_errors: list[dict[str, Any]] = []
    if verify_status:
      flist = client.request(
          "GET",
          f"/api/v6/partstudios/d/{r_did}/w/{r_wid}/e/{r_eid}/features",
          base_url_override=base,
      )
      raw_states = flist.get("featureStates")
      state_items: list[tuple[str, Any]] = []
      if isinstance(raw_states, dict):
        state_items = list(raw_states.items())
      elif isinstance(raw_states, list):
        for st in raw_states:
          if isinstance(st, dict):
            state_items.append((str(st.get("key", "")), st.get("value")))
      for fid_key, st_val in state_items:
        if isinstance(st_val, dict):
          val = str(st_val.get("featureStatus", "OK"))
          msg = str(st_val.get("message", ""))
        else:
          val = str(st_val or "OK")
          msg = ""
        if val not in ("OK", "INFO"):
          feature_errors.append({
              "feature_id": fid_key,
              "status": val,
              "message": msg,
          })

    return {
        "status": "ok" if not feature_errors else "warning",
        "did": r_did,
        "wvmid": r_wid,
        "eid": r_eid,
        "created": created,
        "alias_map": alias_to_fid,
        "feature_errors": feature_errors,
        "ui_url": f"{base}/documents/{r_did}/w/{r_wid}/e/{r_eid}",
        **self._quota_meta(),
    }

  def onshape_eval_or_edit_featurescript(
      self,
      action: str = "eval",
      script: str = "",
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      studio_name: str = "",
  ) -> dict[str, Any]:
    """Evaluates read-only FeatureScript OR manages Feature Studio tabs.

    Args:
      action: `'eval'` (read-only Part Studio FeatureScript query such as
        `evCollision` or face/edge queries), `'get_studio'`, `'create_studio'`,
        or `'put_studio'` (update Feature Studio source in place).
      script: FeatureScript source code for `'eval'` or `'put_studio'`.
      url: Optional Onshape tab URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional Part Studio or Feature Studio element ID.
      studio_name: Tab name when `action='create_studio'`.

    Returns:
      FeatureScript evaluation result, notices, or Feature Studio contents.
    """
    client = self._ensure_client()
    act = (action or "eval").strip().lower()
    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url,
        did=did,
        wvm=wvm,
        wvmid=wvmid,
        eid=eid,
        require_eid=(act != "create_studio"),
        require_workspace=(act in ("create_studio", "put_studio")),
    )
    if act == "eval":
      if not script.strip():
        raise ValueError("FeatureScript `script` is required for action='eval'.")
      res = client.request(
          "POST",
          f"/api/v6/partstudios/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/"
          "featurescript",
          body={"script": script},
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": "eval",
          "result": res.get("result"),
          "console": res.get("console", ""),
          "notices": res.get("notices", []),
          **self._quota_meta(),
      }
    if act == "get_studio":
      res = client.request(
          "GET",
          f"/api/v6/featurestudios/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": "get_studio",
          "eid": r_eid,
          "serialization_version": res.get("serializationVersion", ""),
          "source_microversion": res.get("sourceMicroversion", ""),
          "contents": res.get("contents", ""),
          **self._quota_meta(),
      }
    if act == "create_studio":
      res = client.request(
          "POST",
          f"/api/v6/featurestudios/d/{r_did}/w/{r_wvmid}",
          body={"name": studio_name.strip() or "GemCAD_FeatureStudio"},
          base_url_override=base,
      )
      new_eid = str(res.get("id") or "")
      return {
          "status": "ok",
          "action": "create_studio",
          "eid": new_eid,
          "name": res.get("name", studio_name),
          "ui_url": f"{base}/documents/{r_did}/w/{r_wvmid}/e/{new_eid}",
          **self._quota_meta(),
      }
    if act == "put_studio":
      if not script.strip():
        raise ValueError("FeatureScript `script` is required for put_studio.")
      current = client.request(
          "GET",
          f"/api/v6/featurestudios/d/{r_did}/w/{r_wvmid}/e/{r_eid}",
          base_url_override=base,
      )
      res = client.request(
          "POST",
          f"/api/v6/featurestudios/d/{r_did}/w/{r_wvmid}/e/{r_eid}",
          body={
              "contents": script,
              "serializationVersion": current.get("serializationVersion", ""),
              "sourceMicroversion": current.get("sourceMicroversion", ""),
          },
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": "put_studio",
          "eid": r_eid,
          "source_microversion": res.get("sourceMicroversion", ""),
          "ui_url": f"{base}/documents/{r_did}/w/{r_wvmid}/e/{r_eid}",
          **self._quota_meta(),
      }
    raise ValueError(
        f"Unknown FeatureScript action {act!r}. Choose: eval, get_studio, "
        "create_studio, put_studio."
    )

  def onshape_inspect_brep_and_metadata(
      self,
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      include_features: bool = True,
      include_mass_properties: bool = True,
  ) -> dict[str, Any]:
    """Consolidated 3D Part Studio inspection: parts, bbox, mass, material, tree.

    Args:
      url: Optional Part Studio URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional Part Studio element ID.
      include_features: If True, includes feature tree names and error states.
      include_mass_properties: If True, fetches `/massproperties` (mass/volume).

    Returns:
      Consolidated Part Studio engineering summary.
    """
    client = self._ensure_client()
    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url, did=did, wvm=wvm, wvmid=wvmid, eid=eid
    )
    implicit_eid = not eid.strip() and not (
        url.strip() and parse_onshape_url(url).get("eid")
    )
    resolved_from_non_ps = ""
    try:
      parts_raw = client.request(
          "GET",
          f"/api/v6/parts/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
          base_url_override=base,
      )
    except OnshapeApiError as err:
      if (
          implicit_eid
          and err.status_code == 400
          and "not a part studio" in str(err).lower()
      ):
        fallback_eid = self._resolve_fallback_partstudio_eid(
            client=client,
            base=base,
            did=r_did,
            wvm=r_wvm,
            wvmid=r_wvmid,
            bad_eid=r_eid,
        )
        if fallback_eid:
          resolved_from_non_ps = r_eid
          r_eid = fallback_eid
          parts_raw = client.request(
              "GET",
              f"/api/v6/parts/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
              base_url_override=base,
          )
        else:
          raise
      else:
        raise
    self._last_partstudio_by_doc[(r_did, r_wvmid)] = r_eid
    bbox = client.request(
        "GET",
        f"/api/v6/partstudios/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/"
        "boundingboxes",
        query_params={"includeHidden": "true"},
        base_url_override=base,
    )
    mass_bodies: dict[str, Any] = {}
    if include_mass_properties:
      mass_resp = client.request(
          "GET",
          f"/api/v6/partstudios/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/"
          "massproperties",
          query_params={"massAsGroup": "false"},
          base_url_override=base,
      )
      mass_bodies = (
          mass_resp.get("bodies", {}) if isinstance(mass_resp, dict) else {}
      )

    parts_summary = []
    for part in parts_raw if isinstance(parts_raw, list) else []:
      pid = str(part.get("partId") or "")
      mat = parse_material_dict(part.get("material"))
      app = part.get("appearance") or {}
      col = app.get("color") or {}
      body_mp = mass_bodies.get(pid) or {}
      mass_kg = (body_mp.get("mass") or [None])[0]
      vol_m3 = (body_mp.get("volume") or [None])[0]
      parts_summary.append({
          "part_id": pid,
          "name": part.get("name", ""),
          "body_type": part.get("bodyType", ""),
          "part_number": part.get("partNumber", ""),
          "description": part.get("description", ""),
          "material": mat,
          "role": classify_part_role(
              str(part.get("name") or ""),
              bool(part.get("isStandardContent", False)),
              mat["display_name"],
          ),
          "rgb": [
              col.get("red", 180),
              col.get("green", 180),
              col.get("blue", 180),
          ],
          "mass_g": round(float(mass_kg) * 1000.0, 4) if mass_kg else None,
          "volume_cm3": round(float(vol_m3) * 1e6, 4) if vol_m3 else None,
      })

    bbox_mm: dict[str, float] = {}
    if isinstance(bbox, dict) and "lowX" in bbox:
      bbox_mm = {
          "size_x_mm": round((bbox["highX"] - bbox["lowX"]) * 1000.0, 4),
          "size_y_mm": round((bbox["highY"] - bbox["lowY"]) * 1000.0, 4),
          "size_z_mm": round((bbox["highZ"] - bbox["lowZ"]) * 1000.0, 4),
      }

    features_summary: list[dict[str, Any]] = []
    feature_error_count = 0
    if include_features:
      fresp = client.request(
          "GET",
          f"/api/v6/partstudios/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/features",
          base_url_override=base,
      )
      raw_states = fresp.get("featureStates")
      state_map: dict[str, str] = {}
      if isinstance(raw_states, dict):
        for fid_key, st_val in raw_states.items():
          state_map[str(fid_key)] = (
              str(st_val.get("featureStatus", "OK"))
              if isinstance(st_val, dict)
              else str(st_val or "OK")
          )
      elif isinstance(raw_states, list):
        for st in raw_states:
          if isinstance(st, dict):
            val = st.get("value")
            state_map[str(st.get("key", ""))] = (
                str(val.get("featureStatus", "OK"))
                if isinstance(val, dict)
                else str(val or "OK")
            )
      for feat in fresp.get("features") or []:
        fid = str(feat.get("featureId") or "")
        fst = state_map.get(fid, "OK")
        if fst not in ("OK", "INFO"):
          feature_error_count += 1
        features_summary.append({
            "feature_id": fid,
            "name": feat.get("name", ""),
            "feature_type": feat.get("featureType", ""),
            "suppressed": bool(feat.get("suppressed", False)),
            "status": fst,
        })

    out = {
        "status": "ok",
        "did": r_did,
        "wvm": r_wvm,
        "wvmid": r_wvmid,
        "eid": r_eid,
        "part_count": len(parts_summary),
        "parts": parts_summary,
        "bounding_box_mm": bbox_mm,
        "feature_count": len(features_summary),
        "feature_error_count": feature_error_count,
        "features": features_summary,
        "ui_url": f"{base}/documents/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
        **self._quota_meta(),
    }
    if resolved_from_non_ps:
      out["resolved_from_non_partstudio_eid"] = resolved_from_non_ps
    return out

  def _resolve_fallback_partstudio_eid(
      self,
      *,
      client: OnshapeRestClient,
      base: str,
      did: str,
      wvm: str,
      wvmid: str,
      bad_eid: str,
  ) -> str:
    """Finds a Part Studio element ID when the active tab is non-geometry."""
    cached = self._last_partstudio_by_doc.get((did, wvmid), "")
    if cached and cached != bad_eid:
      return cached
    try:
      elements = client.request(
          "GET",
          f"/api/v6/documents/d/{did}/{wvm}/{wvmid}/elements",
          base_url_override=base,
      )
    except Exception:  # pylint: disable=broad-exception-caught
      return ""
    if not isinstance(elements, list):
      return ""
    for el in elements:
      if not isinstance(el, Mapping):
        continue
      el_id = str(el.get("id") or "").strip()
      el_type = str(el.get("elementType") or el.get("type") or "").upper()
      if el_id and el_id != bad_eid and el_type == "PARTSTUDIO":
        self._last_partstudio_by_doc[(did, wvmid)] = el_id
        return el_id
    return ""

  def _fetch_available_parts(
      self,
      client: OnshapeRestClient,
      base: str,
      did: str,
      wid: str,
      eid: str,
  ) -> list[dict[str, str]]:
    """Fetches current `(partId, name)` entries for an element on 404 recovery."""
    try:
      parts_raw = client.request(
          "GET",
          f"/api/v6/parts/d/{did}/w/{wid}/e/{eid}",
          base_url_override=base,
      )
    except Exception:  # pylint: disable=broad-exception-caught
      return []
    if not isinstance(parts_raw, list):
      return []
    available: list[dict[str, str]] = []
    for part in parts_raw:
      if not isinstance(part, Mapping):
        continue
      pid = str(part.get("partId") or "")
      if pid:
        available.append({
            "partId": pid,
            "part_id": pid,
            "name": str(part.get("name") or ""),
        })
    return available

  @staticmethod
  def _build_part_metadata_payload(
      *,
      name: str = "",
      rgb_raw: Any = "",
      opacity: int = 255,
      part_number: str = "",
      description: str = "",
      material_display_name: str = "",
      density_kg_m3: float = 0.0,
  ) -> dict[str, Any]:
    """Builds an Onshape part `/metadata` POST payload with validated RGB."""
    payload: dict[str, Any] = {}
    if name and str(name).strip():
      payload["name"] = str(name).strip()
    if part_number and str(part_number).strip():
      payload["partNumber"] = str(part_number).strip()
    if description and str(description).strip():
      payload["description"] = str(description).strip()
    if rgb_raw is not None and (
        not isinstance(rgb_raw, str) or rgb_raw.strip()
    ):
      red, green, blue = _parse_rgb_color(rgb_raw)
      payload["appearance"] = {
          "color": {
              "red": red,
              "green": green,
              "blue": blue,
          },
          "opacity": int(opacity),
      }
    if material_display_name and str(material_display_name).strip():
      props = []
      if float(density_kg_m3 or 0.0) > 0:
        props.append({
            "name": "DENS",
            "displayName": "Density",
            "value": float(density_kg_m3),
            "units": "kg/m^3",
        })
      payload["material"] = {
          "displayName": str(material_display_name).strip(),
          "properties": props,
      }
    if not payload:
      raise ValueError("Provide at least one metadata field to update.")
    return payload

  @staticmethod
  def _evaluate_part_metadata_update_response(
      requested_payload: Mapping[str, Any],
      response: Any,
  ) -> tuple[list[str], list[str], bool, str]:
    """Verifies whether requested metadata fields (notably `material`) persisted.

    Real Onshape `POST /api/v6/parts/.../metadata` returns a full part
    metadata snapshot (`defaultColorHash`, `propertySourceTypes`,
    `microversionId`, `appearance`, etc.) and silently drops custom
    `material` payloads that lack a valid Material Library reference while
    still returning HTTP 200.

    Returns:
      Tuple `(applied_fields, unapplied_fields, material_persisted, warning)`.
    """
    requested_fields = sorted(requested_payload.keys())
    if "material" not in requested_payload or not isinstance(response, Mapping):
      return requested_fields, [], True, ""

    is_full_meta_snapshot = not response.get("updated") and any(
        k in response
        for k in (
            "defaultColorHash",
            "propertySourceTypes",
            "microversionId",
            "metadataMicroversion",
            "appearance",
            "isMesh",
            "ordinal",
        )
    )
    resp_mat = response.get("material")
    if isinstance(resp_mat, Mapping):
      disp = str(resp_mat.get("displayName") or "").strip()
      material_persisted = bool(disp) and disp.upper() != "NONE"
    elif "material" in response or is_full_meta_snapshot:
      material_persisted = False
    else:
      material_persisted = True

    if material_persisted:
      return requested_fields, [], True, ""

    applied_fields = [f for f in requested_fields if f != "material"]
    warning = (
        "Onshape accepted the HTTP 200 metadata call but did not persist"
        " 'material' in the returned part metadata (custom material payloads"
        " without a valid Onshape Material Library reference are silently"
        " dropped). Mass properties will remain null until a valid material is"
        " confirmed via `onshape_inspect_brep_and_metadata`."
    )
    return applied_fields, ["material"], False, warning

  def onshape_set_material_and_metadata(
      self,
      part_id: str = "",
      name: str = "",
      rgb_json: str = "",
      opacity: int = 255,
      part_number: str = "",
      description: str = "",
      material_display_name: str = "",
      density_kg_m3: float = 0.0,
      parts_json: str = "",
      url: str = "",
      did: str = "",
      wvmid: str = "",
      eid: str = "",
  ) -> dict[str, Any]:
    """Updates part name, RGB appearance, part metadata, or material properties.

    Supports both single-part updates (`part_id` + field args) and multi-part
    batch updates in one tool call via `parts_json`. Accepts flexible RGB input
    formats (`[r, g, b]`, `(r, g, b)`, `"r,g,b"`, `"#RRGGBB"`,
    `{"red": r, "green": g, "blue": b}`, including nested double-encoded JSON).
    If a stale `part_id` returns HTTP 404, automatically fetches and returns
    `available_parts` for the element.

    Args:
      part_id: Part deterministic ID (e.g. `'JHD'` from inspect). Optional when
        `parts_json` is provided.
      name: Optional new part name.
      rgb_json: Optional RGB color e.g. `"[180, 195, 210]"`, `"180,195,210"`,
        `"#B4C3D2"`, or `'{"red": 180, "green": 195, "blue": 210}'`.
      opacity: Opacity 0..255 (default 255).
      part_number: Optional part number string.
      description: Optional description string.
      material_display_name: Optional material name (e.g. `'6061 Aluminum'`).
      density_kg_m3: Optional density in kg/m^3 when assigning material.
      parts_json: Optional JSON list of per-part update dicts to update multiple
        parts in one call, e.g. `[{"part_id": "JHD", "name": "Housing", "rgb":
        [180, 195, 210], "material_display_name": "6061 Aluminum",
        "density_kg_m3": 2700}]`.
      url: Optional Part Studio URL.
      did: Optional document ID.
      wvmid: Optional workspace ID.
      eid: Optional Part Studio element ID.

    Returns:
      Updated part metadata response (single or batch summary).
    """
    client = self._ensure_client()
    base, r_did, _, r_wid, r_eid = self._resolve_target(
        url=url, did=did, wvm="w", wvmid=wvmid, eid=eid, require_workspace=True
    )

    if parts_json and str(parts_json).strip():
      raw_parts: Any = parts_json
      for _ in range(3):
        if isinstance(raw_parts, str):
          raw_parts = json.loads(raw_parts)
        else:
          break
      if not isinstance(raw_parts, list) or not raw_parts:
        raise ValueError("parts_json must be a non-empty JSON list of dicts.")

      batch_results: list[dict[str, Any]] = []
      available_parts_cache: list[dict[str, str]] | None = None
      succeeded_count = 0
      warning_count = 0
      failed_count = 0

      for idx, raw_item in enumerate(raw_parts):
        if not isinstance(raw_item, Mapping):
          failed_count += 1
          batch_results.append({
              "index": idx,
              "status": "error",
              "error": "Each item in parts_json must be a JSON object.",
          })
          continue
        item_pid = str(
            raw_item.get("part_id") or raw_item.get("partId") or ""
        ).strip()
        if not item_pid:
          failed_count += 1
          batch_results.append({
              "index": idx,
              "status": "error",
              "error": (
                  "Each item in parts_json requires `part_id` (or `partId`)."
              ),
          })
          continue
        item_rgb = raw_item.get("rgb")
        if item_rgb is None:
          item_rgb = raw_item.get("rgb_json")
        if item_rgb is None:
          item_rgb = raw_item.get("color")
        try:
          item_payload = self._build_part_metadata_payload(
              name=str(raw_item.get("name") or ""),
              rgb_raw=item_rgb if item_rgb is not None else "",
              opacity=int(raw_item.get("opacity", opacity)),
              part_number=str(
                  raw_item.get("part_number")
                  or raw_item.get("partNumber")
                  or ""
              ),
              description=str(raw_item.get("description") or ""),
              material_display_name=str(
                  raw_item.get("material_display_name")
                  or raw_item.get("material")
                  or ""
              ),
              density_kg_m3=float(
                  raw_item.get("density_kg_m3")
                  or raw_item.get("density")
                  or 0.0
              ),
          )
          enc_pid = urllib.parse.quote(item_pid, safe="")
          res = client.request(
              "POST",
              f"/api/v6/parts/d/{r_did}/w/{r_wid}/e/{r_eid}/partid/{enc_pid}/"
              "metadata",
              body=item_payload,
              base_url_override=base,
          )
          applied_fields, unapplied_fields, mat_persisted, warn_msg = (
              self._evaluate_part_metadata_update_response(item_payload, res)
          )
          if unapplied_fields:
            warning_count += 1
          else:
            succeeded_count += 1
          item_entry: dict[str, Any] = {
              "index": idx,
              "status": "warning" if unapplied_fields else "ok",
              "part_id": item_pid,
              "updated_fields": applied_fields,
              "response": res,
          }
          if unapplied_fields:
            item_entry["unapplied_fields"] = unapplied_fields
            item_entry["material_persisted"] = mat_persisted
            item_entry["warning"] = warn_msg
          batch_results.append(item_entry)
        except OnshapeApiError as err:
          failed_count += 1
          err_entry: dict[str, Any] = {
              "index": idx,
              "status": "error",
              "part_id": item_pid,
              "error": str(err),
          }
          if err.status_code == 404:
            if available_parts_cache is None:
              available_parts_cache = self._fetch_available_parts(
                  client, base, r_did, r_wid, r_eid
              )
            err_entry["error_code"] = "stale_part_id"
            err_entry["available_parts"] = available_parts_cache
          batch_results.append(err_entry)
        except ValueError as err:
          failed_count += 1
          batch_results.append({
              "index": idx,
              "status": "error",
              "part_id": item_pid,
              "error": str(err),
          })

      if failed_count == 0 and warning_count == 0:
        batch_status = "ok"
      elif succeeded_count == 0 and warning_count == 0:
        batch_status = "error"
      else:
        batch_status = "warning"
      out: dict[str, Any] = {
          "status": batch_status,
          "batch_count": len(raw_parts),
          "updated_count": succeeded_count + warning_count,
          "failed_count": failed_count,
          "results": batch_results,
          **self._quota_meta(),
      }
      if warning_count > 0:
        out["warning_count"] = warning_count
        out["warning"] = (
            f"{warning_count} batch item(s) had unpersisted 'material'"
            " updates; inspect `results` and verify with"
            " `onshape_inspect_brep_and_metadata`."
        )
      if available_parts_cache is not None:
        out["available_parts"] = available_parts_cache
      return out

    clean_pid = part_id.strip()
    if not clean_pid:
      raise ValueError(
          "Provide `part_id` for a single part or `parts_json` for batch "
          "metadata updates."
      )
    payload = self._build_part_metadata_payload(
        name=name,
        rgb_raw=rgb_json,
        opacity=opacity,
        part_number=part_number,
        description=description,
        material_display_name=material_display_name,
        density_kg_m3=density_kg_m3,
    )
    enc_pid = urllib.parse.quote(clean_pid, safe="")
    try:
      res = client.request(
          "POST",
          f"/api/v6/parts/d/{r_did}/w/{r_wid}/e/{r_eid}/partid/{enc_pid}/"
          "metadata",
          body=payload,
          base_url_override=base,
      )
    except OnshapeApiError as err:
      if err.status_code == 404:
        available = self._fetch_available_parts(
            client, base, r_did, r_wid, r_eid
        )
        return {
            "status": "error",
            "error_code": "stale_part_id",
            "part_id": clean_pid,
            "error": (
                f"Part ID {clean_pid!r} not found in element {r_eid!r} "
                "(HTTP 404). Part IDs can change after feature edits; select "
                "a valid `partId` from `available_parts` and retry."
            ),
            "available_parts": available,
            "did": r_did,
            "wvmid": r_wid,
            "eid": r_eid,
            **self._quota_meta(),
        }
      raise
    applied_fields, unapplied_fields, mat_persisted, warn_msg = (
        self._evaluate_part_metadata_update_response(payload, res)
    )
    out_single: dict[str, Any] = {
        "status": "warning" if unapplied_fields else "ok",
        "part_id": clean_pid,
        "updated_fields": applied_fields,
        "response": res,
        **self._quota_meta(),
    }
    if unapplied_fields:
      out_single["unapplied_fields"] = unapplied_fields
      out_single["material_persisted"] = mat_persisted
      out_single["warning"] = warn_msg
    return out_single

  def onshape_assembly_inspect_and_edit(
      self,
      action: str = "inspect",
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      params_json: str = "{}",
  ) -> dict[str, Any]:
    """Inspects or edits an Onshape Assembly or Standard Content catalog/metadata.

    Args:
      action: One of `'inspect'`, `'insert_instance'`, `'insert_instances'`,
        `'transform_occurrences'`, `'add_mate'`, `'add_mate_group'`,
        `'delete_instances'`, `'list_standard_content'`,
        `'get_standard_content_parameters'`, `'get_standard_content_metadata'`,
        or `'set_standard_content_metadata'`.
      url: Optional Assembly URL.
      did: Optional document ID (assembly or standard content document ID).
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional Assembly element ID.
      params_json: Action-specific JSON object (or list for `insert_instances`):
        - `insert_instance`: `{"element_id": "...", "part_id": "",
        "is_assembly": false, "is_whole_part_studio": true}` (inserts Standard
        Content parts via `document_id`, `version_id`, `element_id`, `part_id`,
        and `configuration` matching `BTAssemblyInstanceDefinitionParams`;
        accepts snake_case and camelCase). - `insert_instances`: `{"instances":
        [{"element_id": "...", ...}, ...]}` (or a JSON list directly) to insert
        multiple instances in one call. - `transform_occurrences`:
        `{"occurrence_path": ["inst_id"], "tx_mm": 0, "ty_mm": 0, "tz_mm": 0,
        "rx_deg": 0, "ry_deg": 0, "rz_deg": 0, "is_relative": true}` -
        `add_mate`: `{"name": "Rev_1", "mate_type": "REVOLUTE", "mc1_fid":
        "...", "mc2_fid": "...", "occ_path1": [], "occ_path2": []}` -
        `add_mate_group`: `{"name": "RigidGroup_1", "occurrence_ids": ["inst_1",
        "inst_2"]}` (or `occurrence_paths` for nested paths). -
        `delete_instances`: `{"instance_ids": ["inst_1"]}` -
        `list_standard_content`: `{"query": "ISO 4762", "limit": 50, "offset":
        0}` (lists available Onshape Standard Content via `GET
        /api/v6/standardcontent/list`). - `get_standard_content_parameters`:
        `{"document_id": "<sc_did>"}` (queries `GET
        /api/v6/standardcontent/d/{did}/parametervalues`). -
        `get_standard_content_metadata`: `{"document_id": "<sc_did>",
        "version_id": "<sc_vid>", "element_id": "<sc_eid>", "part_id":
        "<sc_pid>", "configuration": "...", "company_id": "..."}` (passes
        `companyId`, `configuration`, `linkDocumentId`, `thumbnail` as query
        params on `GET
        /api/{v}/metadata/standardcontent/d/{did}/v/{vid}/e/{eid}/p/{pid}`). -
        `set_standard_content_metadata`: either batch metadata property override
        via `POST /api/{v}/metadata/standardcontent/d/{did}` (`document_id`,
        `version_id`, `element_id`, `part_id`, `properties`, optional
        `company_id`, `configuration`, `link_document_id`,
        `apply_to_all_configs=false`, or pre-built `items`) OR custom parameters
        via `POST /api/{v}/standardcontent/d/{did}/customparameters`
        (`document_id`, `specifiers=[{"parameters": [...], "customParameters":
        [...]}]`, optional `company_id`).

    Returns:
      Structured Assembly or Standard Content inspection/edit result.
    """
    client = self._ensure_client()
    act = (action or "inspect").strip().lower()
    parsed_params = json.loads(params_json) if params_json.strip() else {}
    params: dict[str, Any] = (
        parsed_params if isinstance(parsed_params, dict) else {}
    )
    if act in (
        "list_standard_content",
        "get_standard_content_parameters",
        "get_standard_content_metadata",
        "set_standard_content_metadata",
    ):
      sc_base = (
          (parse_onshape_url(url).get("base_url") if url.strip() else "")
          or self.active_base_url
          or client.base_url
      )
      try:
        return self._execute_standard_content_action(
            client=client,
            act=act,
            base=sc_base,
            fallback_did=did.strip() or self.active_did,
            params=params,
        )
      except OnshapeApiError as err:
        return _attach_api_error_fields(
            {
                "status": "error",
                "action": act,
                "error": str(err),
                **self._quota_meta(),
            },
            err,
        )

    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url,
        did=did,
        wvm=wvm,
        wvmid=wvmid,
        eid=eid,
        require_workspace=(act != "inspect"),
    )
    try:
      return self._execute_assembly_action(
          client=client,
          act=act,
          base=base,
          r_did=r_did,
          r_wvm=r_wvm,
          r_wvmid=r_wvmid,
          r_eid=r_eid,
          parsed_params=parsed_params,
          params=params,
      )
    except OnshapeApiError as err:
      return _attach_api_error_fields(
          {
              "status": "error",
              "action": act,
              "error": str(err),
              "did": r_did,
              "wvmid": r_wvmid,
              "eid": r_eid,
              **self._quota_meta(),
          },
          err,
      )

  def _execute_standard_content_action(
      self,
      *,
      client: OnshapeRestClient,
      act: str,
      base: str,
      fallback_did: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Dispatches Onshape Standard Content catalog, parameter, and metadata calls."""
    api_ver = str(
        params.get("api_version") or params.get("apiVersion") or "v6"
    ).strip()
    if not api_ver.startswith("v"):
      api_ver = f"v{api_ver}"
    if not re.fullmatch(r"v\d{1,3}", api_ver):
      raise ValueError(
          f"Invalid Onshape `api_version` {api_ver!r}; expected e.g. 'v6'."
      )

    def _validate_seg(val: str, label: str) -> str:
      cleaned = val.strip()
      if (
          not cleaned
          or cleaned in (".", "..")
          or ".." in cleaned
          or "%" in cleaned
          or "/" in cleaned
          or "\\" in cleaned
          or "?" in cleaned
          or "#" in cleaned
          or any(
              ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in cleaned
          )
      ):
        raise ValueError(f"Invalid Onshape `{label}` path segment: {val!r}.")
      return cleaned

    def _safe_seg(val: str, label: str) -> str:
      return urllib.parse.quote(_validate_seg(val, label), safe="")

    if act == "list_standard_content":
      q_params = (
          dict(params["query_params"])
          if isinstance(params.get("query_params"), Mapping)
          else None
      )
      res = client.request(
          "GET",
          f"/api/{api_ver}/standardcontent/list",
          query_params=q_params,
          base_url_override=base,
      )
      raw_items: list[Any]
      if isinstance(res, list):
        raw_items = res
      elif isinstance(res, Mapping):
        cand = res.get("items") or res.get("standardContent") or []
        raw_items = list(cand) if isinstance(cand, list) else [res]
      else:
        raw_items = []

      query_str = str(params.get("query") or "").strip().lower()
      if query_str:
        filtered = [
            item
            for item in raw_items
            if query_str in json.dumps(
                item, ensure_ascii=False, sort_keys=True
            ).lower()
        ]
      else:
        filtered = raw_items
      limit = max(
          1,
          min(200, _parse_strict_int(params.get("limit"), "limit", default=50)),
      )
      offset = max(
          0, _parse_strict_int(params.get("offset"), "offset", default=0)
      )
      page = filtered[offset : offset + limit]
      return {
          "status": "ok",
          "action": act,
          "query": query_str,
          "total_count": len(raw_items),
          "matched_count": len(filtered),
          "offset": offset,
          "limit": limit,
          "has_more": (offset + len(page)) < len(filtered),
          "items": page,
          **self._quota_meta(),
      }

    sc_did = str(
        params.get("document_id")
        or params.get("documentId")
        or params.get("did")
        or fallback_did
    ).strip()
    if not sc_did:
      raise ValueError(
          f"{act} requires `document_id` (or `did`) of the Standard Content"
          " document."
      )
    sc_did = _safe_seg(sc_did, "document_id")

    if act == "get_standard_content_parameters":
      q_params = (
          dict(params["query_params"])
          if isinstance(params.get("query_params"), Mapping)
          else None
      )
      res = client.request(
          "GET",
          f"/api/{api_ver}/standardcontent/d/{sc_did}/parametervalues",
          query_params=q_params,
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "document_id": sc_did,
          "response": res,
          **self._quota_meta(),
      }

    sc_vid = str(
        params.get("version_id")
        or params.get("versionId")
        or params.get("vid")
        or ""
    ).strip()
    sc_eid = str(
        params.get("element_id")
        or params.get("elementId")
        or params.get("eid")
        or ""
    ).strip()
    sc_pid = str(
        params.get("part_id") or params.get("partId") or params.get("pid") or ""
    ).strip()
    company_id_raw = str(
        params.get("company_id") or params.get("companyId") or ""
    ).strip()
    owner_type_raw = str(
        params.get("owner_type")
        or params.get("otype")
        or ("c" if company_id_raw else "")
    ).strip()
    owner_id_raw = str(
        params.get("owner_id") or params.get("oid") or company_id_raw or ""
    ).strip()
    if sc_vid:
      sc_vid = _safe_seg(sc_vid, "version_id")
    if sc_eid:
      sc_eid = _safe_seg(sc_eid, "element_id")
    if sc_pid:
      sc_pid = _safe_seg(sc_pid, "part_id")
    if company_id_raw:
      company_id_raw = _validate_seg(company_id_raw, "company_id")
    if owner_type_raw:
      owner_type_raw = _validate_seg(owner_type_raw, "owner_type")
    if owner_id_raw:
      owner_id_raw = _validate_seg(owner_id_raw, "owner_id")
    owner_type = (
        urllib.parse.quote(owner_type_raw, safe="") if owner_type_raw else ""
    )
    owner_id = urllib.parse.quote(owner_id_raw, safe="") if owner_id_raw else ""
    eff_company_id = company_id_raw or (
        owner_id_raw if owner_type_raw == "c" else ""
    )
    cfg_str = str(params.get("configuration") or "").strip()
    link_did = str(
        params.get("link_document_id")
        or params.get("linkDocumentId")
        or self.active_did
        or ""
    ).strip()

    if act == "get_standard_content_metadata":
      if not (sc_vid and sc_eid and sc_pid):
        raise ValueError(
            "get_standard_content_metadata requires `document_id`,"
            " `version_id`, `element_id`, and `part_id`."
        )
      meta_path = (
          f"/api/{api_ver}/metadata/standardcontent/d/{sc_did}/v/{sc_vid}"
          f"/e/{sc_eid}/p/{sc_pid}"
      )
      q_meta: dict[str, Any] = {}
      if eff_company_id:
        q_meta["companyId"] = eff_company_id
      if cfg_str:
        q_meta["configuration"] = cfg_str
      if link_did:
        q_meta["linkDocumentId"] = link_did
      if "thumbnail" in params and params["thumbnail"] is not None:
        thumb_flag = _parse_strict_bool(params["thumbnail"], "thumbnail")
        q_meta["thumbnail"] = "true" if thumb_flag else "false"
      res = client.request(
          "GET",
          meta_path,
          query_params=q_meta or None,
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "document_id": sc_did,
          "version_id": sc_vid,
          "element_id": sc_eid,
          "part_id": sc_pid,
          "response": res,
          **self._quota_meta(),
      }

    if act == "set_standard_content_metadata":
      raw_specifiers = params.get("specifiers")
      custom_params = (
          params.get("custom_parameters")
          if params.get("custom_parameters") is not None
          else params.get("customParameters")
      )
      if raw_specifiers is not None or custom_params is not None:
        cp_body: dict[str, Any]
        if raw_specifiers is not None:
          if (
              not isinstance(raw_specifiers, list)
              or not raw_specifiers
              or not all(isinstance(s, Mapping) for s in raw_specifiers)
          ):
            raise ValueError(
                "`specifiers` must be a non-empty list of"
                ' `{"parameters": [...], "customParameters": [...]}` objects.'
            )
          cp_body = {"specifiers": [dict(s) for s in raw_specifiers]}
        elif isinstance(custom_params, Mapping):
          specs_in_map = custom_params.get("specifiers")
          if (
              not isinstance(specs_in_map, list)
              or not specs_in_map
              or not all(isinstance(s, Mapping) for s in specs_in_map)
          ):
            raise ValueError(
                "`custom_parameters` object must contain a non-empty"
                ' `"specifiers"` list of `{"parameters": [...],'
                ' "customParameters": [...]}` objects.'
            )
          cp_body = dict(custom_params)
        elif isinstance(custom_params, list):
          base_params = params.get("parameters")
          if not isinstance(base_params, list) or not base_params:
            raise ValueError(
                "Passing `custom_parameters` as a list requires a non-empty"
                " `parameters` list to form an Onshape `specifiers` entry:"
                ' `{"specifiers": [{"parameters": [...], "customParameters":'
                " [...]}]}`."
            )
          cp_body = {
              "specifiers": [{
                  "parameters": list(base_params),
                  "customParameters": list(custom_params),
              }]
          }
        else:
          raise ValueError(
              "`specifiers` / `custom_parameters` must match Onshape"
              ' `setCustomParameters` (`{"specifiers": [{"parameters": [...],'
              ' "customParameters": [...]}]}`).'
          )
        q_cp: dict[str, Any] = {}
        if eff_company_id:
          q_cp["companyId"] = eff_company_id
        res = client.request(
            "POST",
            f"/api/{api_ver}/standardcontent/d/{sc_did}/customparameters",
            query_params=q_cp or None,
            body=cp_body,
            base_url_override=base,
        )
        return {
            "status": "ok",
            "action": act,
            "mode": "custom_parameters",
            "document_id": sc_did,
            "request_body": cp_body,
            "response": res,
            **self._quota_meta(),
        }

      raw_meta_items = params.get("items")
      apply_all = _parse_strict_bool(
          params["apply_to_all_configs"]
          if "apply_to_all_configs" in params
          else params.get("applyToAllConfigs", False),
          "apply_to_all_configs",
          default=False,
      )
      if raw_meta_items is not None:
        if (
            not isinstance(raw_meta_items, list)
            or not raw_meta_items
            or not all(isinstance(it, Mapping) for it in raw_meta_items)
        ):
          raise ValueError(
              "`items` must be a non-empty list of"
              ' `{"href": "...", "properties": [...]}` objects.'
          )
        body = {"items": [dict(it) for it in raw_meta_items]}
      else:
        if not (sc_vid and sc_eid and sc_pid):
          raise ValueError(
              "set_standard_content_metadata requires either `specifiers` /"
              " `custom_parameters`, `items`, OR (`document_id`, `version_id`,"
              " `element_id`, `part_id`, and `properties`)."
          )
        raw_props = params.get("properties")
        if not isinstance(raw_props, list) or not raw_props:
          raise ValueError(
              "set_standard_content_metadata requires a non-empty `properties`"
              " list of `{propertyId, value}` dicts."
          )
        if owner_type and owner_id:
          item_href_base = (
              f"{base.rstrip('/')}/api/{api_ver}/metadata/standardcontent"
              f"/d/{sc_did}/v/{sc_vid}/e/{sc_eid}/{owner_type}/{owner_id}"
              f"/p/{sc_pid}"
          )
        else:
          item_href_base = (
              f"{base.rstrip('/')}/api/{api_ver}/metadata/standardcontent"
              f"/d/{sc_did}/v/{sc_vid}/e/{sc_eid}/p/{sc_pid}"
          )
        href_q: list[str] = []
        if cfg_str:
          href_q.append(f"configuration={urllib.parse.quote(cfg_str, safe='')}")
        if link_did:
          href_q.append(
              f"linkDocumentId={urllib.parse.quote(link_did, safe='')}"
          )
        href_q.append(f"applyToAllConfigs={'true' if apply_all else 'false'}")
        item_href = f"{item_href_base}?{'&'.join(href_q)}"
        body = {"items": [{"href": item_href, "properties": list(raw_props)}]}

      post_path = f"/api/{api_ver}/metadata/standardcontent/d/{sc_did}"
      q_post: dict[str, Any] = {}
      if link_did:
        q_post["linkDocumentId"] = link_did
      if eff_company_id:
        q_post["companyId"] = eff_company_id
      res = client.request(
          "POST",
          post_path,
          query_params=q_post or None,
          body=body,
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "mode": "metadata_override",
          "document_id": sc_did,
          "version_id": sc_vid,
          "element_id": sc_eid,
          "part_id": sc_pid,
          "apply_to_all_configs": apply_all,
          "request_body": body,
          "response": res,
          **self._quota_meta(),
      }

    raise ValueError(f"Unsupported Standard Content action {act!r}.")

  @staticmethod
  def _extract_assembly_feature_state_map(
      payload: Mapping[str, Any] | None,
  ) -> dict[str, dict[str, Any]]:
    """Extracts `{feature_id: state_dict}` from an Onshape `featureStates` map/list."""
    if not isinstance(payload, Mapping):
      return {}
    raw_states = payload.get("featureStates")
    if not raw_states and isinstance(payload.get("rootAssembly"), Mapping):
      raw_states = payload["rootAssembly"].get("featureStates")
    state_map: dict[str, dict[str, Any]] = {}
    if isinstance(raw_states, dict):
      for k_fid, v_st in raw_states.items():
        if isinstance(v_st, dict):
          state_map[str(k_fid)] = v_st
    elif isinstance(raw_states, list):
      for st_item in raw_states:
        if isinstance(st_item, dict) and st_item.get("key") is not None:
          v_st = st_item.get("value")
          if isinstance(v_st, dict):
            state_map[str(st_item["key"])] = v_st
    return state_map

  @staticmethod
  def _extract_feature_state_msg(state: Mapping[str, Any]) -> str:
    """Extracts human-readable message or notice text from `BTFeatureState`."""
    msg = str(state.get("message") or "").strip()
    if msg:
      return msg
    notices = state.get("notices")
    if isinstance(notices, Sequence) and not isinstance(notices, (str, bytes)):
      parts = [
          str(n.get("message") or "").strip()
          for n in notices
          if isinstance(n, Mapping) and str(n.get("message") or "").strip()
      ]
      if parts:
        return "; ".join(parts)
    return ""

  def _verify_assembly_feature_state(
      self,
      client: OnshapeRestClient,
      base: str,
      r_did: str,
      r_wvm: str,
      r_wvmid: str,
      r_eid: str,
      res: Mapping[str, Any],
      feature_id: str,
  ) -> tuple[str, str]:
    """Reads `featureStatus` from POST response or assembly `/features` lookup."""
    fstate = res.get("featureState")
    if isinstance(fstate, Mapping) and fstate.get("featureStatus"):
      return (
          str(fstate.get("featureStatus") or "").strip(),
          self._extract_feature_state_msg(fstate),
      )
    if feature_id:
      try:
        flist = client.request(
            "GET",
            f"/api/v6/assemblies/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/features",
            query_params={"featureId": feature_id},
            base_url_override=base,
        )
        state_map = self._extract_assembly_feature_state_map(flist)
        st_val = state_map.get(feature_id)
        if isinstance(st_val, Mapping):
          return (
              str(st_val.get("featureStatus") or "").strip(),
              self._extract_feature_state_msg(st_val),
          )
      except OnshapeApiError:
        pass
    return "", ""

  def _build_assembly_feature_result(
      self,
      *,
      client: OnshapeRestClient,
      base: str,
      r_did: str,
      r_wvm: str,
      r_wvmid: str,
      r_eid: str,
      res: Mapping[str, Any],
      base_result: dict[str, Any],
      remediation: str,
      label: str,
  ) -> dict[str, Any]:
    """Attaches Onshape assembly feature solve state and remediation if non-OK."""
    fid = str((res.get("feature") or {}).get("featureId") or "")
    f_status, f_msg = self._verify_assembly_feature_state(
        client, base, r_did, r_wvm, r_wvmid, r_eid, res, fid
    )
    out = {
        **base_result,
        "feature_id": fid,
        "feature_status": f_status or "OK",
        **self._quota_meta(),
    }
    if f_status and f_status not in ("OK", "INFO"):
      out["status"] = "error" if f_status == "ERROR" else "warning"
      out["error"] = (
          f"Onshape created {label} `{fid}` with featureStatus={f_status}"
          + (f": {f_msg}" if f_msg else ".")
      )
      out["feature_message"] = f_msg
      out["remediation"] = remediation
    return out

  def _execute_assembly_action(
      self,
      *,
      client: OnshapeRestClient,
      act: str,
      base: str,
      r_did: str,
      r_wvm: str,
      r_wvmid: str,
      r_eid: str,
      parsed_params: Any,
      params: dict[str, Any],
  ) -> dict[str, Any]:
    """Dispatches a single Onshape assembly inspection or edit action."""
    if act == "inspect":
      asm = client.request(
          "GET",
          f"/api/v6/assemblies/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
          query_params={"includeMateFeatures": "true"},
          base_url_override=base,
      )
      root = asm.get("rootAssembly") or {}
      instances = [
          {
              "id": inst.get("id", ""),
              "name": inst.get("name", ""),
              "type": inst.get("type", ""),
              "document_id": inst.get("documentId", ""),
              "document_version": inst.get("documentVersion", ""),
              "element_id": inst.get("elementId", ""),
              "part_id": inst.get("partId", ""),
              "configuration": inst.get("configuration", ""),
              "full_configuration": inst.get("fullConfiguration", ""),
              "is_standard_content": bool(inst.get("isStandardContent", False)),
              "suppressed": bool(inst.get("suppressed", False)),
          }
          for inst in root.get("instances") or []
      ]
      occurrences = [
          {
              "path": occ.get("path", []),
              "fixed": bool(occ.get("fixed", False)),
              "hidden": bool(occ.get("hidden", False)),
              **decompose_transform_m_to_mm(occ.get("transform") or ()),
          }
          for occ in (root.get("occurrences") or [])
      ]
      state_map = self._extract_assembly_feature_state_map(asm)
      mates = []
      for feat in root.get("features") or []:
        if feat.get("featureType") in ("mate", "mateRelation", "mateGroup"):
          m_fid = str(feat.get("id", feat.get("featureId", "")))
          m_entry: dict[str, Any] = {
              "feature_id": m_fid,
              "name": (feat.get("featureData") or {}).get("name", ""),
              "mate_type": (
                  (feat.get("featureData") or {}).get(
                      "mateType", feat.get("featureType", "")
                  )
              ),
              "suppressed": bool(feat.get("suppressed", False)),
          }
          if m_fid in state_map:
            m_entry["feature_status"] = str(
                state_map[m_fid].get("featureStatus", "")
            )
          mates.append(m_entry)
      return {
          "status": "ok",
          "action": "inspect",
          "did": r_did,
          "wvmid": r_wvmid,
          "eid": r_eid,
          "instance_count": len(instances),
          "standard_content_count": sum(
              1 for inst in instances if inst["is_standard_content"]
          ),
          "instances": instances,
          "occurrences": occurrences,
          "mates": mates,
          "ui_url": f"{base}/documents/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
          **self._quota_meta(),
      }

    if act == "insert_instance":
      body = _build_insert_instance_body(params, r_did)
      res = client.request(
          "POST",
          f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/instances",
          body=body,
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "request_body": body,
          "response": res,
          **self._quota_meta(),
      }

    if act == "insert_instances":
      raw_insts = (
          parsed_params
          if isinstance(parsed_params, list)
          else params.get("instances")
      )
      if not isinstance(raw_insts, list) or not raw_insts:
        raise ValueError(
            "insert_instances requires a non-empty `instances` list in "
            "`params_json`."
        )
      bodies: list[dict[str, Any]] = []
      for idx, raw_inst in enumerate(raw_insts):
        if not isinstance(raw_inst, Mapping):
          raise ValueError(
              f"insert_instances item {idx} must be a JSON object."
          )
        bodies.append(_build_insert_instance_body(raw_inst, r_did))

      inserted: list[dict[str, Any]] = []
      for idx, body in enumerate(bodies):
        try:
          res = client.request(
              "POST",
              f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/instances",
              body=body,
              base_url_override=base,
          )
          inserted.append({
              "index": idx,
              "status": "ok",
              "request_body": body,
              "response": res,
          })
        except Exception as err:  # pylint: disable=broad-exception-caught
          return _attach_api_error_fields(
              {
                  "status": "error",
                  "action": act,
                  "error": str(err),
                  "failed_index": idx,
                  "inserted_count": len(inserted),
                  "results": inserted,
                  **self._quota_meta(),
              },
              err,
          )
      return {
          "status": "ok",
          "action": act,
          "inserted_count": len(inserted),
          "results": inserted,
          **self._quota_meta(),
      }

    if act == "transform_occurrences":
      occ_path = list(params["occurrence_path"])
      want_mat = create_transform_matrix(
          tx_mm=float(params.get("tx_mm", 0.0)),
          ty_mm=float(params.get("ty_mm", 0.0)),
          tz_mm=float(params.get("tz_mm", 0.0)),
          rx_deg=float(params.get("rx_deg", 0.0)),
          ry_deg=float(params.get("ry_deg", 0.0)),
          rz_deg=float(params.get("rz_deg", 0.0)),
      )
      is_relative = bool(params.get("is_relative", True))
      transform_to_send = want_mat
      # If absolute target pose requested on a subassembly, convert safely to
      # relative transform using exact rigid inverse (avoids HTTP 500 drift).
      if bool(params.get("compute_relative_from_current", False)):
        asm = client.request(
            "GET",
            f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}",
            base_url_override=base,
        )
        for occ in (asm.get("rootAssembly") or {}).get("occurrences") or []:
          if occ.get("path") == occ_path and len(occ.get("transform") or ()) == 16:
            inv_cur = invert_rigid_transform(occ["transform"])
            transform_to_send = matmul_4x4(want_mat, inv_cur)
            is_relative = True
            break
      res = client.request(
          "POST",
          f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/"
          "occurrencetransforms",
          body={
              "isRelative": is_relative,
              "occurrences": [{"path": occ_path}],
              "transform": transform_to_send,
          },
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "is_relative": is_relative,
          "occurrence_path": occ_path,
          "response": res,
          **self._quota_meta(),
      }

    if act == "add_mate":
      mate_type = str(params.get("mate_type") or "FASTENED").upper()
      payload = {
          "btType": "BTFeatureDefinitionCall-1406",
          "feature": {
              "btType": "BTMMate-64",
              "featureType": "mate",
              "name": str(params.get("name") or f"Mate_{mate_type}"),
              "suppressed": False,
              "parameters": [
                  {
                      "btType": "BTMParameterEnum-145",
                      "enumName": "Mate type",
                      "parameterId": "mateType",
                      "value": mate_type,
                  },
                  {
                      "btType": "BTMParameterQueryWithOccurrenceList-67",
                      "parameterId": "mateConnectorsQuery",
                      "queries": [
                          {
                              "btType": "BTMFeatureQueryWithOccurrence-157",
                              "featureId": str(params["mc1_fid"]),
                              "path": list(params.get("occ_path1") or ()),
                              "queryData": "",
                          },
                          {
                              "btType": "BTMFeatureQueryWithOccurrence-157",
                              "featureId": str(params["mc2_fid"]),
                              "path": list(params.get("occ_path2") or ()),
                              "queryData": "",
                          },
                      ],
                  },
                  {
                      "btType": "BTMParameterBoolean-144",
                      "parameterId": "limitsEnabled",
                      "value": False,
                  },
              ],
          },
      }
      res = client.request(
          "POST",
          f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/features",
          body=payload,
          base_url_override=base,
      )
      return self._build_assembly_feature_result(
          client=client,
          base=base,
          r_did=r_did,
          r_wvm=r_wvm,
          r_wvmid=r_wvmid,
          r_eid=r_eid,
          res=res,
          base_result={
              "status": "ok",
              "action": act,
              "mate_type": mate_type,
          },
          label="assembly mate",
          remediation=(
              "Verify that at least one occurrence is Fixed/grounded, that both"
              " mate connector `featureId`s (`mc1_fid`, `mc2_fid`) belong to"
              " their respective `occ_path` occurrences (check `Standard"
              " Content` / composite parts), or create assembly-level explicit"
              " mate connectors (`BTMMateConnector-66`) / `add_mate_group`."
          ),
      )

    if act == "add_mate_group":
      raw_occs = (
          params.get("occurrence_paths")
          or params.get("occurrence_ids")
          or params.get("occurrences")
          or params.get("instance_ids")
          or []
      )
      occ_paths: list[list[str]] = []
      if isinstance(raw_occs, Sequence) and not isinstance(raw_occs, str):
        for entry in raw_occs:
          if isinstance(entry, str) and entry.strip():
            occ_paths.append([entry.strip()])
          elif isinstance(entry, Mapping):
            p_val = entry.get("path") or entry.get("occurrence")
            if isinstance(p_val, Sequence) and not isinstance(p_val, str):
              clean_p = [str(s).strip() for s in p_val if str(s).strip()]
              if clean_p:
                occ_paths.append(clean_p)
          elif isinstance(entry, Sequence) and not isinstance(entry, str):
            clean_p = [str(s).strip() for s in entry if str(s).strip()]
            if clean_p:
              occ_paths.append(clean_p)
      if len(occ_paths) < 2:
        raise ValueError(
            "add_mate_group requires at least 2 occurrences in "
            "`occurrence_ids` (e.g. `['inst_1', 'inst_2']`) or "
            "`occurrence_paths`."
        )
      group_name = str(params.get("name") or "MateGroup_1")
      payload = {
          "btType": "BTFeatureDefinitionCall-1406",
          "feature": {
              "btType": "BTMMateGroup-65",
              "featureType": "mateGroup",
              "name": group_name,
              "suppressed": False,
              "parameters": [{
                  "btType": "BTMParameterQueryWithOccurrenceList-67",
                  "parameterId": "occurrencesQuery",
                  "queries": [
                      {
                          "btType": "BTMIndividualOccurrenceQuery-626",
                          "path": occ_path,
                      }
                      for occ_path in occ_paths
                  ],
              }],
          },
      }
      res = client.request(
          "POST",
          f"/api/v6/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/features",
          body=payload,
          base_url_override=base,
      )
      return self._build_assembly_feature_result(
          client=client,
          base=base,
          r_did=r_did,
          r_wvm=r_wvm,
          r_wvmid=r_wvmid,
          r_eid=r_eid,
          res=res,
          base_result={
              "status": "ok",
              "action": act,
              "name": group_name,
              "occurrence_paths": occ_paths,
          },
          label="assembly mate group",
          remediation=(
              "Verify that all `occurrence_paths` exist, are unsuppressed, and"
              " are not over-constrained by conflicting mates."
          ),
      )

    if act == "delete_instances":
      inst_ids = [str(i) for i in (params.get("instance_ids") or ()) if i]
      if not inst_ids:
        raise ValueError("delete_instances requires non-empty `instance_ids`.")
      res = client.request(
          "POST",
          f"/api/v9/assemblies/d/{r_did}/w/{r_wvmid}/e/{r_eid}/modify",
          body={"deleteInstances": inst_ids},
          base_url_override=base,
      )
      return {
          "status": "ok",
          "action": act,
          "deleted_instance_ids": inst_ids,
          "response": res,
          **self._quota_meta(),
      }

    raise ValueError(
        f"Unsupported assembly action {act!r}. Choose: inspect, "
        "insert_instance, insert_instances, transform_occurrences, add_mate, "
        "add_mate_group, delete_instances, list_standard_content, "
        "get_standard_content_parameters, get_standard_content_metadata, "
        "set_standard_content_metadata."
    )

  def onshape_render_shaded_views(
      self,
      views_csv: str = "iso,front,right,top",
      element_kind: str = "partstudios",
      output_dir: str = "",
      prefix: str = "onshape_view",
      width: int = 1000,
      height: int = 800,
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
  ) -> dict[str, Any]:
    """Renders multi-angle shaded PNG views of a Part Studio or Assembly.

    Args:
      views_csv: Comma-separated view names (`iso,front,right,top,back,left,bottom`).
      element_kind: `'partstudios'` or `'assemblies'`.
      output_dir: Local folder for PNGs (defaults to session scratch dir).
      prefix: Output filename prefix.
      width: Image width in pixels.
      height: Image height in pixels.
      url: Optional Onshape tab URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional element ID.

    Returns:
      Mapping of view names to local PNG paths for `read_file` visual checks.
    """
    clean_prefix = _validate_onshape_view_prefix(prefix)
    out_dir = _validate_onshape_output_dir(
        output_dir.strip() or self.scratch_dir
    )
    matrices = _standard_view_matrices()
    requested = [v.strip().lower() for v in views_csv.split(",") if v.strip()]
    view_specs: list[tuple[str, str]] = []
    for vname in requested:
      vmat = matrices.get(vname)
      if not vmat:
        raise ValueError(
            f"Unknown view {vname!r}. Valid: {sorted(matrices.keys())}"
        )
      _validate_onshape_view_output_path(out_dir, clean_prefix, vname)
      view_specs.append((vname, vmat))

    client = self._ensure_client()
    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url, did=did, wvm=wvm, wvmid=wvmid, eid=eid
    )
    kind = (
        "assemblies"
        if "assem" in (element_kind or "").strip().lower()
        else "partstudios"
    )
    implicit_eid = not eid.strip() and not (
        url.strip() and parse_onshape_url(url).get("eid")
    )
    if (
        kind == "partstudios"
        and implicit_eid
        and self.active_element_type.strip().upper()
        in ("VARIABLESTUDIO", "FEATURESTUDIO", "BOM", "APPLICATION")
    ):
      fallback_eid = self._resolve_fallback_partstudio_eid(
          client=client,
          base=base,
          did=r_did,
          wvm=r_wvm,
          wvmid=r_wvmid,
          bad_eid=r_eid,
      )
      if fallback_eid:
        r_eid = fallback_eid
    os.makedirs(out_dir, exist_ok=True)

    def _render_one(vspec: tuple[str, str]) -> tuple[str, str]:
      vname, vmat = vspec
      res = client.request(
          "GET",
          f"/api/v6/{kind}/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/shadedviews",
          query_params={
              "viewMatrix": vmat,
              "outputWidth": int(width),
              "outputHeight": int(height),
              "pixelSize": 0,
              "edges": "show",
              "useAntiAliasing": "true",
          },
          base_url_override=base,
      )
      images = res.get("images") or []
      if not images:
        raise OnshapeApiError(f"Onshape returned no image for view {vname!r}.")
      checked_path = _validate_onshape_view_output_path(
          out_dir, clean_prefix, vname
      )
      _write_file_bytes_nofollow(checked_path, base64.b64decode(images[0]))
      return (vname, checked_path)

    saved: dict[str, str] = {}
    if len(view_specs) <= 1:
      for spec_item in view_specs:
        vname, out_path = _render_one(spec_item)
        saved[vname] = out_path
    else:
      max_workers = min(4, len(view_specs))
      with concurrent.futures.ThreadPoolExecutor(
          max_workers=max_workers
      ) as pool:
        futures = [pool.submit(_render_one, spec) for spec in view_specs]
        for fut in futures:
          vname, out_path = fut.result()
          saved[vname] = out_path

    return {
        "status": "ok",
        "element_kind": kind,
        "saved_views": saved,
        "ui_url": f"{base}/documents/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}",
        **self._quota_meta(),
    }

  def onshape_export_cad_and_handoff(
      self,
      export_format: str = "STEP",
      element_kind: str = "partstudios",
      output_path: str = "",
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      poll_timeout_s: float = 120.0,
      translation_id: str = "",
  ) -> dict[str, Any]:
    """Exports Part Studio or Assembly to STEP/STL/PARASOLID/GLTF for handoffs.

    Exports exact B-Rep geometry locally so it can immediately feed
    `calculix_gmsh_run_fea` (solving Onshape's UI-only FEA limitation),
    `blender_studio_render`, SOLIDWORKS, Siemens NX, PTC Creo, or KiCad.

    Args:
      export_format: `'STEP'`, `'STL'`, `'PARASOLID'`, or `'GLTF'`.
      element_kind: `'partstudios'` or `'assemblies'`.
      output_path: Local file destination (auto-named in scratch dir if empty).
      url: Optional Onshape tab URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional element ID.
      poll_timeout_s: Max seconds to wait for async Onshape translation.
      translation_id: Optional existing Onshape translation ID from a previous
        `status='in_progress'` response to resume polling and download without
        starting a duplicate export job.

    Returns:
      Exported local file path, byte size, and suggested GemCAD handoff tools,
      or `status='in_progress'` with `translation_id` if translation is still
      active when `poll_timeout_s` elapses.
    """
    fmt = (export_format or "STEP").strip().upper()
    ext_map = {
        "STEP": ".step",
        "STL": ".stl",
        "PARASOLID": ".x_t",
        "GLTF": ".glb",
    }
    if fmt not in ext_map:
      raise ValueError(
          f"Unsupported export_format {fmt!r}. Choose: {sorted(ext_map.keys())}"
      )
    allowed_exts = _ONSHAPE_EXPORT_ALLOWED_EXTENSIONS[fmt]
    explicit_dest = ""
    if output_path.strip():
      explicit_dest = _validate_onshape_export_path(
          output_path, allowed_extensions=allowed_exts, format_label=fmt
      )
    client = self._ensure_client()
    base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
        url=url, did=did, wvm=wvm, wvmid=wvmid, eid=eid
    )
    kind = (
        "assemblies"
        if "assem" in (element_kind or "").strip().lower()
        else "partstudios"
    )
    implicit_eid = not eid.strip() and not (
        url.strip() and parse_onshape_url(url).get("eid")
    )
    if (
        kind == "partstudios"
        and implicit_eid
        and self.active_element_type.strip().upper()
        in ("VARIABLESTUDIO", "FEATURESTUDIO", "BOM", "APPLICATION")
    ):
      fallback_eid = self._resolve_fallback_partstudio_eid(
          client=client,
          base=base,
          did=r_did,
          wvm=r_wvm,
          wvmid=r_wvmid,
          bad_eid=r_eid,
      )
      if fallback_eid:
        r_eid = fallback_eid
    dest = explicit_dest or _safe_default_export_dest(
        self.scratch_dir,
        "onshape",
        r_eid,
        ext_map[fmt],
        allowed_extensions=allowed_exts,
        format_label=fmt,
    )
    os.makedirs(os.path.dirname(dest), exist_ok=True)

    # Start or resume asynchronous translation (works uniformly for Part
    # Studios & Assemblies across STEP/STL/PARASOLID/GLTF).
    resume_tid = str(translation_id or "").strip()
    if resume_tid:
      trans_id = resume_tid
      trans = client.request(
          "GET",
          f"/api/v6/translations/{trans_id}",
          base_url_override=base,
      )
    else:
      trans_body: dict[str, Any] = {
          "formatName": fmt,
          "storeInDocument": False,
          "flattenAssemblies": False,
          "includeExportIds": True,
      }
      if fmt == "GLTF":
        # Onshape /translations rejects GLTF exports without a tessellation
        # detail preset ("Invalid GLTF detail parameters were specified.").
        trans_body["resolution"] = "medium"
      trans = client.request(
          "POST",
          f"/api/v6/{kind}/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/translations",
          body=trans_body,
          base_url_override=base,
      )
      trans_id = str(trans.get("id") or "")
    trans = _poll_translation_with_backoff(
        client,
        trans_id,
        trans,
        base_url_override=base,
        poll_timeout_s=float(poll_timeout_s),
    )
    state = str(trans.get("requestState") or "")

    if state == "FAILED":
      raise OnshapeApiError(
          f"Onshape translation {trans_id} failed: "
          f"{trans.get('failureReason', '')}"
      )
    if state != "DONE":
      return {
          "status": "in_progress",
          "ok": True,
          "busy": True,
          "busy_reason": "onshape_translation_active",
          "wait_for_user": False,
          "recommended_poll_after_s": 5,
          "export_format": fmt,
          "output_path": dest,
          "translation_id": trans_id,
          "translation_state": state or "ACTIVE",
          "poll_api_path": f"/api/v6/translations/{trans_id}",
          "next_action": (
              "Re-call onshape_export_cad_and_handoff("
              f"export_format={fmt!r}, translation_id={trans_id!r}, "
              f"output_path={dest!r}) to resume polling and download once DONE."
          ),
          **self._quota_meta(),
      }
    ext_ids = trans.get("resultExternalDataIds") or []
    if not ext_ids:
      raise OnshapeApiError(
          f"Onshape translation {trans_id} completed without external data IDs."
      )
    raw_bytes = client.request(
        "GET",
        f"/api/v6/documents/d/{r_did}/externaldata/{ext_ids[0]}",
        headers={"Accept": "application/octet-stream"},
        timeout=120.0,
        base_url_override=base,
        allow_download_redirect=True,
    )
    if not isinstance(raw_bytes, bytes):
      raw_bytes = str(raw_bytes).encode("utf-8")
    _write_file_bytes_nofollow(dest, raw_bytes)

    return {
        "status": "ok",
        "export_format": fmt,
        "output_path": dest,
        "bytes": len(raw_bytes),
        "translation_id": trans_id,
        "recommended_handoffs": [
            "calculix_gmsh_run_fea (3D structural/thermal/modal/buckling FEA)",
            "blender_studio_render (Cycles hero/cutaway/exploded render)",
            "gemcad_multidisciplinary_artifact_index",
        ],
        **self._quota_meta(),
    }

  def onshape_import_cad(
      self,
      file_path: str,
      translate: bool = True,
      flatten_assemblies: bool = True,
      create_composite: bool = False,
      y_axis_is_up: bool = True,
      poll_timeout_s: float = 0.0,
      url: str = "",
      did: str = "",
      wvmid: str = "",
  ) -> dict[str, Any]:
    """Uploads a local STEP/STL/Parasolid/SOLIDWORKS file into Onshape.

    Args:
      file_path: Local path to `.step`, `.stp`, `.stl`, `.x_t`, `.sldprt`, etc.
      translate: If True, translates upload into a native Onshape Part Studio.
      flatten_assemblies: If True, flattens sub-assemblies into one Part Studio.
      create_composite: If True, collapses multi-body COTS into a composite.
      y_axis_is_up: Set True for Y-up meshes/STEP files.
      poll_timeout_s: Optional seconds > 0 (e.g. 60.0–180.0) to poll async
        translation completion via `_poll_translation_with_backoff` instead of
        polling `/api/v6/translations` manually.
      url: Optional target Onshape document URL.
      did: Optional document ID.
      wvmid: Optional workspace ID.

    Returns:
      Uploaded element metadata and translated Part Studio reference.

    Raises:
      FileNotFoundError: When `file_path` does not exist locally.
      OnshapeApiError: When the upload fails or `poll_timeout_s > 0` observes
        `requestState == 'FAILED'`.
    """
    abs_file = _validate_onshape_import_path(file_path)
    _preflight_onshape_import_file(
        abs_file, max_bytes=_ONSHAPE_IMPORT_MAX_BYTES
    )
    client = self._ensure_client()
    base, r_did, _, r_wid, _ = self._resolve_target(
        url=url,
        did=did,
        wvm="w",
        wvmid=wvmid,
        require_eid=False,
        require_workspace=True,
    )
    res = client.upload_blob_element(
        r_did,
        r_wid,
        abs_file,
        translate=translate,
        flatten_assemblies=flatten_assemblies,
        create_composite=create_composite,
        y_axis_is_up=y_axis_is_up,
        base_url_override=base,
    )
    new_eid = str(res.get("id") or "")
    trans_id = str(res.get("translationId") or "")
    trans_state = str(res.get("translationStatus") or "")
    result_eids: list[str] = []

    if translate and float(poll_timeout_s) > 0.0:
      initial_trans: dict[str, Any] = {}
      if not trans_id:
        trans_list = client.request(
            "GET",
            f"/api/v6/translations/d/{r_did}",
            base_url_override=base,
        )
        items = (
            trans_list.get("items") if isinstance(trans_list, Mapping) else None
        ) or []
        upload_name = str(res.get("name") or os.path.basename(abs_file))
        for item in items:
          if not isinstance(item, Mapping):
            continue
          if (
              new_eid and str(item.get("requestElementId") or "") == new_eid
          ) or str(item.get("name") or "") == upload_name:
            trans_id = str(item.get("id") or "")
            initial_trans = dict(item)
            break
      if trans_id:
        trans = _poll_translation_with_backoff(
            client,
            trans_id,
            initial_trans or {"id": trans_id, "requestState": "ACTIVE"},
            base_url_override=base,
            poll_timeout_s=float(poll_timeout_s),
        )
        trans_state = str(trans.get("requestState") or "")
        if trans_state == "FAILED":
          raise OnshapeApiError(
              f"Onshape import translation {trans_id} failed: "
              f"{trans.get('failureReason', '')}"
          )
        raw_res_eids = trans.get("resultElementIds") or []
        if isinstance(raw_res_eids, list):
          result_eids = [str(e) for e in raw_res_eids if str(e)]

    out: dict[str, Any] = {
        "status": "ok",
        "uploaded_file": abs_file,
        "did": r_did,
        "wvmid": r_wid,
        "element_id": new_eid,
        "name": res.get("name", os.path.basename(abs_file)),
        "note": (
            "If copying an importForeign feature into another Part Studio, "
            "keep this translated backing tab alive so the blob reference "
            "stays healthy."
        ),
        "ui_url": (
            f"{base}/documents/{r_did}/w/{r_wid}/e/{new_eid}" if new_eid else ""
        ),
        **self._quota_meta(),
    }
    if trans_id:
      out["translation_id"] = trans_id
      out["poll_api_path"] = f"/api/v6/translations/{trans_id}"
    if trans_state:
      out["translation_state"] = trans_state
    if result_eids:
      out["result_element_ids"] = result_eids
      out["translated_ui_urls"] = [
          f"{base}/documents/{r_did}/w/{r_wid}/e/{eid_item}"
          for eid_item in result_eids
      ]
    return out

  def onshape_execute_api_or_drawing(
      self,
      mode: str = "raw_api",
      method: str = "GET",
      api_path: str = "",
      query_json: str = "{}",
      body_json: str = "",
      output_path: str = "",
      url: str = "",
      did: str = "",
      wvm: str = "",
      wvmid: str = "",
      eid: str = "",
      translation_id: str = "",
      poll_timeout_s: float = 30.0,
  ) -> dict[str, Any]:
    """Inspects/exports 2D Drawings OR executes any authenticated Onshape REST call.

    Args:
      mode: `'raw_api'`, `'drawing_inspect'`, or `'drawing_export_pdf'`.
      method: HTTP method for `raw_api` (`GET`, `POST`, `PUT`, `DELETE`).
      api_path: API path for `raw_api` (e.g. `'/api/v6/documents'`).
      query_json: Optional JSON dict of query parameters.
      body_json: Optional JSON body string for POST/PUT.
      output_path: Local PDF destination for `drawing_export_pdf`.
      url: Optional Onshape Drawing/Document URL.
      did: Optional document ID.
      wvm: Optional `'w'`|`'v'`|`'m'`.
      wvmid: Optional workspace/version ID.
      eid: Optional Drawing element ID.
      translation_id: Optional existing Onshape translation ID to resume polling
        in `mode='drawing_export_pdf'`.
      poll_timeout_s: Max seconds to wait for async drawing PDF translation
        before returning non-error `status='in_progress'` (default 30s).

    Returns:
      Parsed JSON response, drawing summary, or exported PDF path.
    """
    m_norm = (mode or "raw_api").strip().lower()
    explicit_pdf_dest = ""
    if m_norm == "drawing_export_pdf" and output_path.strip():
      explicit_pdf_dest = _validate_onshape_export_path(
          output_path,
          allowed_extensions=_ONSHAPE_DRAWING_PDF_EXTENSIONS,
          format_label="PDF",
      )
    client = self._ensure_client()

    if m_norm == "drawing_inspect":
      base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
          url=url, did=did, wvm=wvm, wvmid=wvmid, eid=eid
      )
      views = client.request(
          "GET",
          f"/api/v6/drawings/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/views",
          base_url_override=base,
      )
      return {
          "status": "ok",
          "mode": "drawing_inspect",
          "did": r_did,
          "wvmid": r_wvmid,
          "eid": r_eid,
          "views": views,
          "note": (
              "For full ASME Y14.5 / Y14.100 automated dimensioning and GD&T "
              "authoring, see repo/prototypes/gdm/users/gregoryxie/"
              "onshape_mcp."
          ),
          **self._quota_meta(),
      }

    if m_norm == "drawing_export_pdf":
      base, r_did, r_wvm, r_wvmid, r_eid = self._resolve_target(
          url=url, did=did, wvm=wvm, wvmid=wvmid, eid=eid
      )
      dest = explicit_pdf_dest or _safe_default_export_dest(
          self.scratch_dir,
          "onshape_drawing",
          r_eid,
          ".pdf",
          allowed_extensions=_ONSHAPE_DRAWING_PDF_EXTENSIONS,
          format_label="PDF",
      )
      resume_tid = str(translation_id or "").strip()
      if resume_tid:
        trans_id = resume_tid
        trans = client.request(
            "GET",
            f"/api/v6/translations/{trans_id}",
            base_url_override=base,
        )
      else:
        trans = client.request(
            "POST",
            f"/api/v6/drawings/d/{r_did}/{r_wvm}/{r_wvmid}/e/{r_eid}/translations",
            body={"formatName": "PDF", "storeInDocument": False},
            base_url_override=base,
        )
        trans_id = str(trans.get("id") or "")
      trans = _poll_translation_with_backoff(
          client,
          trans_id,
          trans,
          base_url_override=base,
          poll_timeout_s=float(poll_timeout_s),
      )
      state = str(trans.get("requestState") or "")
      if state == "FAILED":
        raise OnshapeApiError(
            f"Drawing PDF translation {trans_id} failed: "
            f"{trans.get('failureReason', '')}"
        )
      if state != "DONE":
        return {
            "status": "in_progress",
            "ok": True,
            "busy": True,
            "busy_reason": "onshape_translation_active",
            "wait_for_user": False,
            "recommended_poll_after_s": 5,
            "mode": "drawing_export_pdf",
            "output_path": dest,
            "translation_id": trans_id,
            "translation_state": state or "ACTIVE",
            "poll_api_path": f"/api/v6/translations/{trans_id}",
            "next_action": (
                "Re-call onshape_execute_api_or_drawing("
                f"mode='drawing_export_pdf', translation_id={trans_id!r}, "
                f"output_path={dest!r}) to resume polling and download once"
                " DONE."
            ),
            **self._quota_meta(),
        }
      ext_ids = trans.get("resultExternalDataIds") or []
      pdf_bytes = client.request(
          "GET",
          f"/api/v6/documents/d/{r_did}/externaldata/{ext_ids[0]}",
          headers={"Accept": "application/octet-stream"},
          base_url_override=base,
          allow_download_redirect=True,
      )
      os.makedirs(os.path.dirname(dest), exist_ok=True)
      pdf_payload = (
          pdf_bytes
          if isinstance(pdf_bytes, bytes)
          else str(pdf_bytes).encode("utf-8")
      )
      _write_file_bytes_nofollow(dest, pdf_payload)
      return {
          "status": "ok",
          "mode": "drawing_export_pdf",
          "output_path": dest,
          "bytes": len(pdf_payload),
          **self._quota_meta(),
      }

    if m_norm == "raw_api":
      if not api_path.strip():
        raise ValueError("`api_path` is required for mode='raw_api'.")
      q_params = json.loads(query_json) if query_json.strip() else None
      body_obj = json.loads(body_json) if body_json.strip() else None
      clean_method = method.upper()
      clean_path = api_path.strip()
      clean_path, q_params, limit_warning = _clamp_raw_api_limit_if_needed(
          clean_method, clean_path, q_params
      )
      try:
        allow_dl_redir = (
            clean_method in ("GET", "HEAD")
            and body_obj is None
            and _is_safe_binary_download_path(clean_path)
        )
        req_kwargs: dict[str, Any] = {
            "query_params": q_params,
            "body": body_obj,
        }
        if allow_dl_redir:
          req_kwargs["allow_download_redirect"] = True
        res = client.request(
            clean_method,
            clean_path,
            **req_kwargs,
        )
      except OnshapeApiError as err:
        if (
            err.status_code == 403
            and clean_method == "DELETE"
            and "/elements" in clean_path.lower()
        ):
          return {
              "status": "error",
              "mode": "raw_api",
              "error_code": "delete_element_forbidden",
              "http_status": 403,
              "api_path": clean_path,
              "error": str(err),
              "remediation": [
                  (
                      "Delete individual features inside the tab via "
                      "`onshape_create_native_features` with "
                      '`{"type": "delete_feature", "feature_id": "..."}`'
                      " instead of deleting the element tab."
                  ),
                  (
                      "Verify your Onshape API key includes the `OAuth2Delete` "
                      "scope (or regenerate an API key with Delete permission)."
                  ),
                  (
                      "Work in an isolated `DEV` branch via "
                      "`onshape_create_or_open_document(action="
                      '"branch_workspace", branch_name="DEV")`.'
                  ),
              ],
              **self._quota_meta(),
          }
        if err.status_code == 400 and not err.remediation:
          err_low = str(err).lower()
          if (
              "/featurescript" in clean_path.lower()
              and "linkedhashmap" in err_low
              and "start_array" in err_low
          ):
            err.remediation = (
                "POST /partstudios/.../featurescript expects `queries` to be a"
                " JSON object `{}` (mapping query names to lists of"
                " deterministic IDs), not an array `[]` — or use"
                " `onshape_eval_or_edit_featurescript`."
            )
          elif "origintype" in err_low and "mate connector" in err_low:
            err.remediation = (
                "Onshape `mateConnector` features require"
                " `enumName='OriginCreationType'` for `originType` (with"
                " `originQuery` / optional `ownerPart`), or use"
                " `onshape_create_native_features` with"
                " `type='mate_connector'`."
            )
        raise
      if isinstance(res, bytes):
        active_fn = getattr(client, "_active_secrets", None)
        active_tokens = tuple(active_fn()) if callable(active_fn) else ()
        max_tok_len = max(
            (len(s.encode("utf-8")) * 3 for s in active_tokens), default=0
        )
        preview_bytes = _redact_bytes(res[: 256 + max_tok_len], active_tokens)[
            :256
        ]
        out_bytes: dict[str, Any] = {
            "status": "ok",
            "mode": "raw_api",
            "bytes_len": len(res),
            "base64_preview": base64.b64encode(preview_bytes).decode("ascii"),
            **self._quota_meta(),
        }
        if limit_warning:
          out_bytes["warning"] = limit_warning
        return out_bytes
      out_raw: dict[str, Any] = {
          "status": "ok",
          "mode": "raw_api",
          "response": res,
          **self._quota_meta(),
      }
      if limit_warning:
        out_raw["warning"] = limit_warning
      if isinstance(res, Mapping):
        feature_state = res.get("featureState")
        if isinstance(feature_state, Mapping):
          feature_status = (
              str(feature_state.get("featureStatus") or "").strip().upper()
          )
          if feature_status in ("ERROR", "WARNING"):
            out_raw["feature_status"] = feature_status
            raw_msgs = (
                feature_state.get("featureMessages")
                or feature_state.get("messages")
                or feature_state.get("message")
            )
            feature_messages: list[str] = []
            if isinstance(raw_msgs, Sequence) and not isinstance(
                raw_msgs, (str, bytes)
            ):
              for msg_item in raw_msgs:
                if isinstance(msg_item, Mapping):
                  text = str(
                      msg_item.get("message")
                      or msg_item.get("statusCode")
                      or msg_item
                  ).strip()
                else:
                  text = str(msg_item).strip()
                if text:
                  feature_messages.append(text)
            elif isinstance(raw_msgs, str) and raw_msgs.strip():
              feature_messages.append(raw_msgs.strip())
            if feature_messages:
              out_raw["feature_messages"] = feature_messages
            msg_suffix = (
                f": {'; '.join(feature_messages[:3])}"
                if feature_messages
                else ""
            )
            feature_warning = (
                f"Onshape feature returned featureStatus={feature_status!r}"
                f"{msg_suffix}. Inspect `response.featureState` before assuming"
                " the feature regenerated cleanly."
            )
            existing_warning = str(out_raw.get("warning") or "").strip()
            out_raw["warning"] = (
                f"{existing_warning} {feature_warning}".strip()
                if existing_warning
                else feature_warning
            )
      return out_raw

    raise ValueError(
        f"Unknown mode {m_norm!r}. Choose: raw_api, drawing_inspect, "
        "drawing_export_pdf."
    )


def build_onshape_customization_spec(
    session: OnshapeStatefulSession,
) -> Any:
  """Builds the 14-tool Antigravity customization spec for `OnshapeStatefulSession`."""
  tools: tuple[Callable[..., Any], ...] = (
      session.onshape_session_info,
      session.onshape_entitlement_audit,
      session.onshape_list_documents_and_elements,
      session.onshape_create_or_open_document,
      session.onshape_manage_variables,
      session.onshape_create_native_features,
      session.onshape_eval_or_edit_featurescript,
      session.onshape_inspect_brep_and_metadata,
      session.onshape_set_material_and_metadata,
      session.onshape_assembly_inspect_and_edit,
      session.onshape_render_shaded_views,
      session.onshape_export_cad_and_handoff,
      session.onshape_import_cad,
      session.onshape_execute_api_or_drawing,
  )
  if types is not None and hasattr(types, "CustomizationSpec"):
    return types.CustomizationSpec(
        provider_name="gemcad_onshape",
        tools=list(tools),
        strict_argument_validation=False,
        function_call_timeout_seconds=_resolve_function_call_timeout_seconds(),
    )
  return _FallbackCustomizationSpec(
      provider_name="gemcad_onshape",
      tools=tools,
  )
