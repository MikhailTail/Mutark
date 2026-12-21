"""External-mode runtime boundary & DLP-safe diagnostic envelope helper."""

from __future__ import annotations

from collections.abc import Mapping
import os
import re
import sys
import types
from typing import Any

_URL_RE = re.compile(r"[a-z][a-z0-9+.-]{1,20}://[^\s,;'\")<>]+", re.IGNORECASE)
_ABS_POSIX_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9+/_-])/+(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*"
)
_FALLBACK_ABS_POSIX_PATH_RE = re.compile(
    r"(?<!\w)/+(?:[A-Za-z0-9._-]+/)+[A-Za-z0-9._-]*"
)
_ABS_WIN_PATH_RE = re.compile(r"(?:\b[A-Za-z]:\\|\\\\)(?:[^\s,;'\")<>]+)")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_SECRET_KEYS_RE = (
    r"token|secret|apikey|api_key|password|passwd|authorization|cookie|"
    r"bearer|basic|oauth"
)
_AUTH_HEADER_RE = re.compile(
    r"(?i:\bauthorization[ \t]*[:=][ \t]*)[A-Za-z0-9._-]+"
    rf"[ \t]+(?!(?i:(?:{_SECRET_KEYS_RE})\b[ \t]*[:=]|"
    r"(?:bearer|basic|oauth)\b[ \t]+))[^\s,;'\")<>]+"
    r"|(?i:\b(?:bearer|basic|oauth))[ \t]+"
    r"(?=[A-Za-z0-9._\-+/=]*(?:[0-9._\-+/=]|[a-z][A-Z]))"
    r"[A-Za-z0-9._\-+/=]{6,}"
)
_SECRET_ASSIGN_RE = re.compile(
    rf"(?i)\b({_SECRET_KEYS_RE})[ \t]*[:=][ \t]*[^\s,;'\")<>]+"
)
_KNOWN_TOKEN_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:sk[_-]|pk[_-]|ghp|gho|ghu|ghs|ghr|glpat|"
    r"xox[baprs]|AIza|AKIA|ASIA|ya29|eyJ)[A-Za-z0-9._\-+/=]{8,}"
    r"(?![A-Za-z0-9._\-+/=])"
)
_HEX_SECRET_RE = re.compile(r"\b[A-Fa-f0-9]{24,}\b")
_OPAQUE_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9+/_-])"
    r"(?=[A-Za-z0-9+/_-]*[A-Za-z])"
    r"(?=[A-Za-z0-9+/_-]*(?:[\d+/]|={1,2}(?![A-Za-z0-9+/=_-])))"
    r"(?:[A-Za-z0-9+/_-]{24,}={0,2}|[A-Za-z0-9+/_-]{23}=|[A-Za-z0-9+/_-]{22}==)"
    r"(?![A-Za-z0-9+/=_-])"
)
_LONG_UPPERCASE_SECRET_RE = re.compile(
    r"(?<![A-Za-z0-9+/_-])"
    r"(?=[A-Za-z0-9+/_-]*[A-Z])"
    r"[A-Za-z0-9+/_-]{32,}={0,2}"
    r"(?![A-Za-z0-9+/=_-])"
)


def is_external_mode(*, env: Mapping[str, str] | None = None) -> bool:
  """Always returns True in the external Antigravity Marketplace archive."""
  del env
  return True


def load_corp_module(
    module_name: str, *, env: Mapping[str, str] | None = None
) -> types.ModuleType | None:
  """Enterprise overlay hook — always returns None in external mode."""
  del module_name, env
  return None


def get_corp_default_license_endpoints(
    suite: str,
    *,
    env: Mapping[str, str] | None = None,
) -> tuple[tuple[str, int], ...]:
  """Returns `()` in external mode (no corporate default license endpoints)."""
  del suite, env
  return ()


def _detect_os_family() -> str:
  if os.name == "nt" or sys.platform.startswith("win"):
    return "windows"
  if sys.platform == "darwin":
    return "macos"
  if sys.platform.startswith("linux"):
    return "linux"
  return "other"


def _sanitize_field(value: Any, *, max_len: int = 96) -> str:
  """Redacts URIs, emails, secrets, and filesystem paths from a field value."""
  raw = str(value or "").strip()
  if not raw:
    return ""
  clean = _URL_RE.sub("<redacted_uri>", raw)
  clean = _EMAIL_RE.sub("<redacted_email>", clean)
  clean = _AUTH_HEADER_RE.sub("<redacted_auth>", clean)
  clean = _SECRET_ASSIGN_RE.sub(r"\1=<redacted>", clean)
  clean = _ABS_WIN_PATH_RE.sub("<redacted_path>", clean)
  clean = _ABS_POSIX_PATH_RE.sub("<redacted_path>", clean)
  clean = _KNOWN_TOKEN_PREFIX_RE.sub("<redacted_token>", clean)
  clean = _HEX_SECRET_RE.sub("<redacted_token>", clean)
  clean = _OPAQUE_TOKEN_RE.sub("<redacted_token>", clean)
  clean = _LONG_UPPERCASE_SECRET_RE.sub("<redacted_token>", clean)
  clean = _FALLBACK_ABS_POSIX_PATH_RE.sub("<redacted_path>", clean)
  clean = re.sub(r"\s+", " ", clean).strip()
  return clean[:max_len].rstrip()


def build_diagnostic_envelope(
    *,
    error_class: str,
    adapter_kind: str,
    failure_stage: str,
    verification_state: str = "unknown",
    missing_dependency: str = "",
    fallback_used: str = "",
    kernel_version: str = "",
    os_family: str | None = None,
) -> dict[str, str]:
  """Builds a compact, strictly DLP-safe structured diagnostic envelope."""
  return {
      "schema_version": "1",
      "error_class": _sanitize_field(error_class, max_len=64) or "unknown",
      "adapter_kind": _sanitize_field(adapter_kind, max_len=48) or "core",
      "os_family": _sanitize_field(
          os_family or _detect_os_family(), max_len=24
      ),
      "kernel_version": _sanitize_field(kernel_version, max_len=48),
      "failure_stage": _sanitize_field(failure_stage, max_len=48) or "runtime",
      "verification_state": (
          _sanitize_field(verification_state, max_len=32) or "unknown"
      ),
      "missing_dependency": _sanitize_field(missing_dependency, max_len=64),
      "fallback_used": _sanitize_field(fallback_used, max_len=64),
  }
