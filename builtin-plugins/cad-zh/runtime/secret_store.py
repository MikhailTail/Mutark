"""Cross-OS native secret store and redaction helpers for GemCAD connectors.

Stores user-configured connector credentials outside config JSON and outside
`${PLUGIN_ROOT}`, using pure Python stdlib with zero third-party dependencies:

  1. Explicit environment variable override (`GEMCAD_SECRET_<NORMALIZED_KEY>`).
  2. Native OS keychain / credential protection:
     - macOS (`darwin`): `/usr/bin/security` generic password under service
       `"com.google.antigravity.cad"`.
     - Windows (`nt`): In-process Win32 DPAPI via `ctypes`
       (`crypt32.CryptProtectData` / `CryptUnprotectData` with
       `CRYPTPROTECT_UI_FORBIDDEN`, `CurrentUser` scope, zero PowerShell so it
       works under `ConstrainedLanguage` and WDAC) stored as opaque `.dpapi`
       blobs under `${PLUGIN_DATA}/secrets/`.
     - Linux: `secret-tool` (`libsecret`) when a session keyring is available,
       falling back to an authenticated encrypted owner-only (`0600`) file store
       under `${PLUGIN_DATA}/secrets/`.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
import contextlib
import ctypes
import errno
import hmac
import ipaddress
import json
import os
import pathlib
import re
import secrets
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.parse

try:
  import fcntl  # pylint: disable=g-import-not-at-top
except ImportError:  # pragma: no cover - Windows
  fcntl = None  # type: ignore[assignment]

try:
  import msvcrt  # pylint: disable=g-import-not-at-top
except ImportError:  # pragma: no cover - POSIX
  msvcrt = None  # type: ignore[assignment]

_KEY_INDEX_THREAD_LOCK = threading.RLock()
_KEY_INDEX_LOCK_LOCAL = threading.local()

KEYCHAIN_SERVICE = "com.google.antigravity.cad"
ENV_SECRET_PREFIX = "GEMCAD_SECRET_"
_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_ENV_NON_ALNUM_RE = re.compile(r"[^A-Za-z0-9]+")
_MACOS_SECURITY_FORBIDDEN_CHARS = frozenset({"\r", "\n", "\x00"})
SENSITIVE_HEADER_NAMES = frozenset({
    "authorization",
    "proxy-authorization",
    "x-api-key",
    "api-key",
    "apikey",
    "private-token",
    "arena_session_id",
    "cookie",
    "set-cookie",
    "x-digikey-client-secret",
    "x-auth-token",
})
_DEFAULT_SUBPROCESS_TIMEOUT_S = 10.0
_CRYPTPROTECT_UI_FORBIDDEN = 0x1
_MASTER_KEY_BYTES = 32
# `os.link` errnos meaning the filesystem cannot create hard links at all.
_HARD_LINK_UNSUPPORTED_ERRNOS = frozenset({
    errno.EPERM,
    errno.EOPNOTSUPP,
    errno.ENOTSUP,
    errno.EMLINK,
    errno.ENOSYS,
})


class _DataBlob(ctypes.Structure):
  """Win32 `CRYPTOAPI_BLOB` / `DATA_BLOB` structure for in-process DPAPI."""

  _fields_ = [
      ("cbData", ctypes.c_uint32),
      ("pbData", ctypes.c_void_p),
  ]


def _get_windows_dpapi_dlls(
    crypt32: Any = None,
    kernel32: Any = None,
) -> tuple[Any, Any]:
  """Returns configured `(crypt32, kernel32)` handles for Win32 DPAPI."""
  if crypt32 is None or kernel32 is None:
    windll = getattr(ctypes, "windll", None)
    if windll is None:
      raise SecretStoreError(
          "Windows DPAPI (`ctypes.windll`) is unavailable on this platform."
      )
    crypt32 = crypt32 if crypt32 is not None else windll.crypt32
    kernel32 = kernel32 if kernel32 is not None else windll.kernel32
  crypt32.CryptProtectData.argtypes = [
      ctypes.POINTER(_DataBlob),
      ctypes.c_wchar_p,
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.POINTER(_DataBlob),
  ]
  crypt32.CryptProtectData.restype = ctypes.c_int
  crypt32.CryptUnprotectData.argtypes = [
      ctypes.POINTER(_DataBlob),
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.c_uint32,
      ctypes.POINTER(_DataBlob),
  ]
  crypt32.CryptUnprotectData.restype = ctypes.c_int
  kernel32.LocalFree.argtypes = [ctypes.c_void_p]
  kernel32.LocalFree.restype = ctypes.c_void_p
  return crypt32, kernel32


def windows_dpapi_protect_bytes(
    data: bytes,
    *,
    crypt32: Any = None,
    kernel32: Any = None,
) -> bytes:
  """Encrypts raw bytes in-process with Win32 `CryptProtectData`."""
  c32, k32 = _get_windows_dpapi_dlls(crypt32=crypt32, kernel32=kernel32)
  buf = ctypes.create_string_buffer(data, len(data)) if data else None
  in_blob = _DataBlob(
      cbData=len(data),
      pbData=ctypes.cast(buf, ctypes.c_void_p) if buf is not None else None,
  )
  out_blob = _DataBlob()
  ok = c32.CryptProtectData(
      ctypes.byref(in_blob),
      KEYCHAIN_SERVICE,
      None,
      None,
      None,
      _CRYPTPROTECT_UI_FORBIDDEN,
      ctypes.byref(out_blob),
  )
  if not ok:
    raise SecretStoreError(
        "Windows DPAPI CryptProtectData failed."
    )
  try:
    if not out_blob.pbData or out_blob.cbData <= 0:
      raise SecretStoreError(
          "Windows DPAPI CryptProtectData returned an empty buffer."
      )
    return ctypes.string_at(out_blob.pbData, out_blob.cbData)
  finally:
    if out_blob.pbData:
      k32.LocalFree(out_blob.pbData)


def windows_dpapi_unprotect_bytes(
    blob: bytes,
    *,
    crypt32: Any = None,
    kernel32: Any = None,
) -> bytes:
  """Decrypts raw DPAPI bytes in-process with Win32 `CryptUnprotectData`."""
  c32, k32 = _get_windows_dpapi_dlls(crypt32=crypt32, kernel32=kernel32)
  buf = ctypes.create_string_buffer(blob, len(blob)) if blob else None
  in_blob = _DataBlob(
      cbData=len(blob),
      pbData=ctypes.cast(buf, ctypes.c_void_p) if buf is not None else None,
  )
  out_blob = _DataBlob()
  ok = c32.CryptUnprotectData(
      ctypes.byref(in_blob),
      None,
      None,
      None,
      None,
      _CRYPTPROTECT_UI_FORBIDDEN,
      ctypes.byref(out_blob),
  )
  if not ok:
    raise SecretStoreError(
        "Windows DPAPI CryptUnprotectData failed."
    )
  try:
    if not out_blob.pbData:
      return b""
    return ctypes.string_at(out_blob.pbData, out_blob.cbData)
  finally:
    if out_blob.pbData:
      k32.LocalFree(out_blob.pbData)


class SecretStoreError(RuntimeError):  # pylint: disable=g-bad-exception-name
  """Raised when reading, writing, or validating a secret fails."""


def normalize_secret_key(key: str) -> str:
  """Validates and normalizes a logical secret reference key.

  Args:
    key: Logical secret key (for example `"digikey.client_secret"`).

  Returns:
    Lowercased normalized key safe for keychain accounts and filenames.

  Raises:
    ValueError: If the key is empty, contains path traversal, or has invalid
      characters.
  """
  cleaned = str(key or "").strip()
  # Validate before lowercasing so non-ASCII characters that case-fold to
  # ASCII (for example the Kelvin sign U+212A -> "k") cannot alias a key.
  if not cleaned or ".." in cleaned or not _SAFE_KEY_RE.fullmatch(cleaned):
    raise ValueError(
        "Invalid secret key: expected 1-128 characters matching"
        " [A-Za-z0-9_.-] without '..'."
    )
  return cleaned.lower()


def env_var_name(key: str) -> str:
  """Maps a logical secret key to its `GEMCAD_SECRET_<KEY>` env var name."""
  norm = normalize_secret_key(key)
  token = _ENV_NON_ALNUM_RE.sub("_", norm).strip("_").upper()
  return f"{ENV_SECRET_PREFIX}{token}"


def _coerce_timestamp(raw: Any) -> float:
  """Coerces a numeric timestamp field from JSON metadata to `float`."""
  if isinstance(raw, (int, float)) and not isinstance(raw, bool):
    return float(raw)
  return 0.0


_BAD_ORIGIN_HOST_CHARS = frozenset("/\\@;?#[]%:")


def _is_control_char(ch: str) -> bool:
  """Returns True for C0, DEL, or C1 Unicode control characters."""
  code = ord(ch)
  return code < 0x20 or 0x7F <= code <= 0x9F


def _is_valid_port_text(raw: str) -> bool:
  return bool(raw) and raw.isascii() and raw.isdigit()


def _parse_canonical_origin(url: str, *, allow_path: bool) -> str:
  """Validates `url` and returns its canonical `scheme://host:port` origin."""
  if not isinstance(url, str) or any(_is_control_char(ch) for ch in url):
    raise ValueError("Invalid origin: must be a string without control chars.")
  cleaned = url.strip(" ")
  if not cleaned or any(ch.isspace() for ch in cleaned):
    raise ValueError("Invalid origin: must be a non-empty http(s) origin.")
  if not allow_path and any(sep in cleaned for sep in ("?", "#", ";")):
    raise ValueError("Invalid origin: path, query, or fragment is forbidden.")
  try:
    parsed = urllib.parse.urlparse(cleaned)
    raw_hostname = parsed.hostname
    parsed_port = parsed.port
  except ValueError as exc:
    raise ValueError(f"Invalid origin: {exc}") from exc
  scheme = parsed.scheme.lower()
  if scheme not in ("http", "https"):
    raise ValueError(f"Invalid origin scheme {scheme!r}: expected http(s).")
  if (
      parsed.username is not None
      or parsed.password is not None
      or "@" in parsed.netloc
      or "\\" in parsed.netloc
  ):
    raise ValueError("Invalid origin: embedded userinfo is forbidden.")
  if not allow_path and (
      parsed.path not in ("", "/")
      or parsed.params
      or parsed.query
      or parsed.fragment
  ):
    raise ValueError("Invalid origin: expected bare scheme://host[:port].")
  raw_host = (raw_hostname or "").strip().lower().rstrip(".")
  if not raw_host or any(ch.isspace() for ch in raw_host):
    raise ValueError("Invalid origin: missing or malformed hostname.")
  if "[" in parsed.netloc or "]" in parsed.netloc or ":" in raw_host:
    if not parsed.netloc.startswith("[") or "]" not in parsed.netloc:
      raise ValueError(f"Invalid origin IPv6 host {raw_host!r}.")
    bracket_host, rest = parsed.netloc[1:].split("]", 1)
    if "%" in bracket_host:
      raise ValueError(f"Invalid origin IPv6 zone ID in {bracket_host!r}.")
    if rest and (not rest.startswith(":") or not _is_valid_port_text(rest[1:])):
      raise ValueError(f"Invalid origin port in {parsed.netloc!r}.")
    try:
      host_part = f"[{ipaddress.IPv6Address(bracket_host)}]"
    except ValueError as exc:
      raise ValueError(f"Invalid origin IPv6 host {bracket_host!r}.") from exc
  else:
    if ":" in parsed.netloc and not _is_valid_port_text(
        parsed.netloc.rsplit(":", 1)[1]
    ):
      raise ValueError("Invalid origin port.")
    if raw_host.startswith(".") or ".." in raw_host or "%" in raw_host:
      raise ValueError(f"Invalid origin hostname {raw_host!r}.")
    try:
      ascii_host = raw_host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
      raise ValueError(f"Invalid origin hostname {raw_host!r}: {exc}") from exc
    if (
        not ascii_host
        or ascii_host.startswith(".")
        or ".." in ascii_host
        or any(ch in _BAD_ORIGIN_HOST_CHARS for ch in ascii_host)
        or any(ch.isspace() or _is_control_char(ch) for ch in ascii_host)
    ):
      raise ValueError(f"Invalid origin hostname {raw_host!r}.")
    host_part = ascii_host
  port = (
      parsed_port
      if parsed_port is not None
      else (443 if scheme == "https" else 80)
  )
  if port < 1 or port > 65535:
    raise ValueError(f"Invalid origin port: {port}.")
  return f"{scheme}://{host_part}:{port}"


def normalize_origin(url: str) -> str:
  """Validates a bare origin and returns canonical `scheme://host:port`."""
  return _parse_canonical_origin(url, allow_path=False)


def origin_from_url(url: str) -> str:
  """Extracts canonical `scheme://host:port` from a full HTTP(S) URL."""
  return _parse_canonical_origin(url, allow_path=True)


def _is_inside_directory(path: pathlib.Path, parent: pathlib.Path) -> bool:
  """Returns True when `path` equals `parent` or resides inside `parent`."""
  try:
    resolved_path = path.expanduser().resolve()
    resolved_parent = parent.expanduser().resolve()
    resolved_path.relative_to(resolved_parent)
    return True
  except (OSError, ValueError):
    return False


def resolve_data_dir(
    data_dir: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    platform_name: str | None = None,
) -> pathlib.Path:
  """Resolves the writable `${PLUGIN_DATA}` directory, never `${PLUGIN_ROOT}`.

  Precedence:
    1. Explicit `data_dir` argument.
    2. `GEMCAD_DATA_DIR` environment variable.
    3. `ANTIGRAVITY_PLUGIN_DATA` environment variable.
    4. OS-standard user application data directory.

  Args:
    data_dir: Optional explicit data directory override.
    env: Optional environment mapping override (defaults to `os.environ`).
    platform_name: Optional `sys.platform` override for testing.

  Returns:
    Resolved `pathlib.Path` for persistent plugin state.

  Raises:
    SecretStoreError: If an explicit or environment `data_dir` points inside
      `GEMCAD_PLUGIN_ROOT`.
  """
  eff_env = os.environ if env is None else env
  eff_platform = sys.platform if platform_name is None else platform_name
  plugin_root_raw = str(eff_env.get("GEMCAD_PLUGIN_ROOT") or "").strip()
  plugin_root = (
      pathlib.Path(plugin_root_raw).expanduser() if plugin_root_raw else None
  )

  candidate: pathlib.Path | None = None
  if data_dir is not None and str(data_dir).strip():
    candidate = pathlib.Path(data_dir).expanduser()
  else:
    for env_key in (
        "GEMCAD_DATA_DIR",
        "ANTIGRAVITY_PLUGIN_DATA",
        "PLUGIN_DATA",
    ):
      raw = str(eff_env.get(env_key) or "").strip()
      if raw:
        candidate = pathlib.Path(raw).expanduser()
        break

  if candidate is not None:
    if plugin_root is not None and _is_inside_directory(candidate, plugin_root):
      raise SecretStoreError(
          "Refusing to store secrets inside GEMCAD_PLUGIN_ROOT; configure"
          " GEMCAD_DATA_DIR or ANTIGRAVITY_PLUGIN_DATA outside the install"
          " directory."
      )
    return candidate

  home = pathlib.Path.home()
  if eff_platform.startswith("win"):
    local_app_data = str(eff_env.get("LOCALAPPDATA") or "").strip()
    base = (
        pathlib.Path(local_app_data).expanduser()
        if local_app_data
        else home / "AppData" / "Local"
    )
    return base / "GemCAD"
  if eff_platform == "darwin":
    return home / "Library" / "Application Support" / "GemCAD"
  xdg = str(eff_env.get("XDG_DATA_HOME") or "").strip()
  base = pathlib.Path(xdg).expanduser() if xdg else home / ".local" / "share"
  return base / "gemcad"


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
  """Returns True for POSIX symlinks and Windows symlinks/NTFS junctions."""
  attrs = int(getattr(st, "st_file_attributes", 0) or 0)
  return (
      stat.S_ISLNK(st.st_mode)
      or bool(int(getattr(st, "st_reparse_tag", 0) or 0))
      or bool(attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT)
  )


_POSIX_SYSTEM_SYMLINK_ANCESTORS = frozenset(
    {"/var", "/tmp", "/etc", "/var/run"}
)


def _reject_symlink_or_junction_dir(
    path: pathlib.Path, *, require_exists: bool = False
) -> None:
  """Raises `SecretStoreError` if `path` or any ancestor is a symlink/junction."""
  if ".." in path.parts:
    raise SecretStoreError(
        f"Refusing private directory path with parent traversal: {path}"
    )
  is_junc = getattr(os.path, "isjunction", None)
  abs_p = os.path.abspath(str(path))
  candidates: list[str] = [abs_p]
  cur = os.path.dirname(abs_p)
  while cur and cur != os.path.dirname(cur):
    candidates.append(cur)
    cur = os.path.dirname(cur)
  for comp in reversed(candidates):
    if callable(is_junc) and bool(is_junc(comp)):
      raise SecretStoreError(
          f"Refusing to use symlinked or junctioned private directory: {comp}"
      )
    try:
      st = os.lstat(comp)
    except FileNotFoundError as exc:
      if require_exists:
        raise SecretStoreError(
            f"Private directory component missing after creation: {comp}"
        ) from exc
      break
    if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
      if (
          os.name != "nt"
          and comp != abs_p
          and comp in _POSIX_SYSTEM_SYMLINK_ANCESTORS
          and getattr(st, "st_uid", -1) == 0
          and stat.S_ISLNK(st.st_mode)
          and os.path.isdir(comp)
      ):
        continue
      raise SecretStoreError(
          f"Refusing to use symlinked or junctioned private directory: {comp}"
      )


class _WinSecurityAttributes(ctypes.Structure):
  _fields_ = [
      ("nLength", ctypes.c_uint32),
      ("lpSecurityDescriptor", ctypes.c_void_p),
      ("bInheritHandle", ctypes.c_int),
  ]


class _WinByHandleFileInfo(ctypes.Structure):
  _fields_ = [
      ("dwFileAttributes", ctypes.c_uint32),
      ("ftCreationTimeLow", ctypes.c_uint32),
      ("ftCreationTimeHigh", ctypes.c_uint32),
      ("ftLastAccessTimeLow", ctypes.c_uint32),
      ("ftLastAccessTimeHigh", ctypes.c_uint32),
      ("ftLastWriteTimeLow", ctypes.c_uint32),
      ("ftLastWriteTimeHigh", ctypes.c_uint32),
      ("dwVolumeSerialNumber", ctypes.c_uint32),
      ("nFileSizeHigh", ctypes.c_uint32),
      ("nFileSizeLow", ctypes.c_uint32),
      ("nNumberOfLinks", ctypes.c_uint32),
      ("nFileIndexHigh", ctypes.c_uint32),
      ("nFileIndexLow", ctypes.c_uint32),
  ]


_WIN_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_WIN_FILE_ATTRIBUTE_DIRECTORY = 0x10
_WIN_FILE_ATTRIBUTE_NORMAL = 0x80
_WIN_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_WIN_GENERIC_WRITE = 0x40000000
_WIN_READ_CONTROL_WRITE_DAC = 0x00060000
_WIN_FILE_SHARE_ALL = 0x7
_WIN_CREATE_NEW = 1
_WIN_OPEN_EXISTING = 3
_WIN_FILE_FLAG_DIR_NOFOLLOW = 0x02200000
_WIN_OWNER_SECURITY_INFORMATION = 0x00000001
_WIN_PROTECTED_DACL_INFO = 0x80000004
_WIN_TOKEN_QUERY = 0x0008
_WIN_TOKEN_USER = 1
_WIN_TOKEN_OWNER = 4
_WINDOWS_SID_RE = re.compile(r"^S-1-\d+(?:-\d+)+$")
_WIN_ACL_DLL_LOCK = threading.Lock()
_WIN_ACL_DLL_CACHE: tuple[Any, Any] | None = None


def _get_windows_acl_dlls() -> tuple[Any, Any]:
  """Returns private cached `(advapi32, kernel32)` handles with signatures."""
  global _WIN_ACL_DLL_CACHE
  win_dll_cls: Any = getattr(ctypes, "WinDLL", None)
  if win_dll_cls is None:
    windll: Any = getattr(ctypes, "windll", None)
    if windll is None:
      raise SecretStoreError(
          "Win32 ctypes.WinDLL unavailable for ACL hardening"
      )
    return windll.advapi32, windll.kernel32
  with _WIN_ACL_DLL_LOCK:
    if _WIN_ACL_DLL_CACHE is not None:
      return _WIN_ACL_DLL_CACHE
    advapi32 = win_dll_cls("advapi32", use_last_error=True)
    kernel32 = win_dll_cls("kernel32", use_last_error=True)

    advapi32.OpenProcessToken.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_uint32),
    ]
    advapi32.GetTokenInformation.restype = ctypes.c_int
    advapi32.EqualSid.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    advapi32.EqualSid.restype = ctypes.c_int
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
    advapi32.GetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    advapi32.GetSecurityInfo.restype = ctypes.c_uint32
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = (
        ctypes.c_int
    )
    advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_int),
    ]
    advapi32.GetSecurityDescriptorDacl.restype = ctypes.c_int
    advapi32.SetSecurityInfo.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    advapi32.SetSecurityInfo.restype = ctypes.c_uint32
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.CreateFileW.argtypes = [
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_void_p,
    ]
    kernel32.CreateFileW.restype = ctypes.c_void_p
    kernel32.GetFileInformationByHandle.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(_WinByHandleFileInfo),
    ]
    kernel32.GetFileInformationByHandle.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    _WIN_ACL_DLL_CACHE = (advapi32, kernel32)
    return advapi32, kernel32


def _build_windows_sddl_descriptor(
    advapi32: Any, kernel32: Any, sddl: str, path: pathlib.Path
) -> tuple[ctypes.c_void_p, ctypes.c_void_p]:
  """Converts `sddl` into `(sd_ptr, dacl_ptr)`, rejecting NULL DACLs."""
  sd_ptr = ctypes.c_void_p()
  if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
      sddl, 1, ctypes.byref(sd_ptr), None
  ):
    raise SecretStoreError(
        "ConvertStringSecurityDescriptorToSecurityDescriptorW failed for"
        f" {path}"
    )
  dacl_present = ctypes.c_int(0)
  dacl_ptr = ctypes.c_void_p()
  dacl_defaulted = ctypes.c_int(0)
  if (
      not advapi32.GetSecurityDescriptorDacl(
          sd_ptr,
          ctypes.byref(dacl_present),
          ctypes.byref(dacl_ptr),
          ctypes.byref(dacl_defaulted),
      )
      or not dacl_present.value
      or not dacl_ptr.value
  ):
    if sd_ptr.value:
      kernel32.LocalFree(sd_ptr)
    raise SecretStoreError(f"GetSecurityDescriptorDacl failed for {path}")
  return sd_ptr, dacl_ptr


def _get_windows_current_user_sid(
    advapi32: Any, kernel32: Any
) -> tuple[str, list[ctypes.c_void_p], tuple[Any, ...]]:
  """Queries the current process token for `(sid_str, allowed_owner_sids, bufs)`."""
  token = ctypes.c_void_p(0)
  if not advapi32.OpenProcessToken(
      kernel32.GetCurrentProcess(), _WIN_TOKEN_QUERY, ctypes.byref(token)
  ):
    raise SecretStoreError("Failed to open current Windows process token")
  sid_wptr = ctypes.c_void_p(0)
  try:
    needed = ctypes.c_uint32(0)
    advapi32.GetTokenInformation(
        token, _WIN_TOKEN_USER, None, 0, ctypes.byref(needed)
    )
    if not needed.value:
      raise SecretStoreError("Failed to query current Windows user SID")
    user_buf = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetTokenInformation(
        token, _WIN_TOKEN_USER, user_buf, needed.value, ctypes.byref(needed)
    ):
      raise SecretStoreError("Failed to read current Windows user SID")
    cur_sid = ctypes.c_void_p.from_buffer(user_buf)
    if not cur_sid.value:
      raise SecretStoreError("Current Windows process token returned empty SID")
    if (
        not advapi32.ConvertSidToStringSidW(cur_sid, ctypes.byref(sid_wptr))
        or not sid_wptr.value
    ):
      raise SecretStoreError("Failed to format current Windows user SID")
    sid_str = ctypes.wstring_at(sid_wptr.value)
    if not _WINDOWS_SID_RE.fullmatch(sid_str):
      raise SecretStoreError(f"Invalid Windows user SID: {sid_str!r}")
    allowed_sids: list[ctypes.c_void_p] = [cur_sid]
    bufs: list[Any] = [user_buf]
    # Under an elevated Administrator token, mkdir() creates directories owned
    # by TokenOwner (e.g. BUILTIN\Administrators) rather than TokenUser.
    owner_needed = ctypes.c_uint32(0)
    advapi32.GetTokenInformation(
        token, _WIN_TOKEN_OWNER, None, 0, ctypes.byref(owner_needed)
    )
    if owner_needed.value:
      owner_buf = ctypes.create_string_buffer(owner_needed.value)
      if advapi32.GetTokenInformation(
          token,
          _WIN_TOKEN_OWNER,
          owner_buf,
          owner_needed.value,
          ctypes.byref(owner_needed),
      ):
        token_owner_sid = ctypes.c_void_p.from_buffer(owner_buf)
        if token_owner_sid.value:
          allowed_sids.append(token_owner_sid)
          bufs.append(owner_buf)
    return sid_str, allowed_sids, tuple(bufs)
  finally:
    if sid_wptr.value:
      kernel32.LocalFree(sid_wptr)
    if token.value:
      kernel32.CloseHandle(token)


def _harden_windows_dir_acl(path: pathlib.Path) -> None:
  """Verifies owner + non-reparse handle and replaces Windows dir DACL."""
  if os.name != "nt":
    return
  advapi32, kernel32 = _get_windows_acl_dlls()
  sid, allowed_owner_sids, sid_bufs = _get_windows_current_user_sid(
      advapi32, kernel32
  )
  sd_ptr, dacl_ptr = _build_windows_sddl_descriptor(
      advapi32, kernel32, f"D:P(A;OICI;FA;;;{sid})", path
  )
  handle: Any = None
  try:
    handle = kernel32.CreateFileW(
        str(path),
        _WIN_READ_CONTROL_WRITE_DAC,
        _WIN_FILE_SHARE_ALL,
        None,
        _WIN_OPEN_EXISTING,
        _WIN_FILE_FLAG_DIR_NOFOLLOW,
        None,
    )
    if handle in (None, 0, -1, _WIN_INVALID_HANDLE_VALUE):
      raise SecretStoreError(
          f"CreateFileW failed opening directory {path} for ACL hardening"
      )
    info = _WinByHandleFileInfo()
    if not kernel32.GetFileInformationByHandle(handle, ctypes.byref(info)):
      raise SecretStoreError(f"GetFileInformationByHandle failed for {path}")
    attrs = int(info.dwFileAttributes)
    if not (attrs & _WIN_FILE_ATTRIBUTE_DIRECTORY) or (
        attrs & _WIN_FILE_ATTRIBUTE_REPARSE_POINT
    ):
      raise SecretStoreError(
          f"Refusing to use symlinked or junctioned private directory: {path}"
      )
    owner_sid = ctypes.c_void_p(0)
    owner_sd = ctypes.c_void_p(0)
    try:
      owner_rc = int(
          advapi32.GetSecurityInfo(
              handle,
              1,
              _WIN_OWNER_SECURITY_INFORMATION,
              ctypes.byref(owner_sid),
              None,
              None,
              None,
              ctypes.byref(owner_sd),
          )
      )
      if (
          owner_rc != 0
          or not owner_sid.value
          or not any(
              advapi32.EqualSid(owner_sid, allowed_sid)
              for allowed_sid in allowed_owner_sids
          )
      ):
        raise SecretStoreError(
            f"Private directory {path} is not owned by the current Windows user"
        )
    finally:
      if owner_sd.value:
        kernel32.LocalFree(owner_sd)
    rc = int(
        advapi32.SetSecurityInfo(
            handle,
            1,
            _WIN_PROTECTED_DACL_INFO,
            None,
            None,
            dacl_ptr,
            None,
        )
    )
    if rc != 0:
      raise SecretStoreError(
          f"Win32 SetSecurityInfo failed on directory {path} (err={rc})"
      )
  finally:
    del sid_bufs
    if handle not in (None, 0, -1, _WIN_INVALID_HANDLE_VALUE):
      kernel32.CloseHandle(handle)
    if sd_ptr.value:
      kernel32.LocalFree(sd_ptr)


def _open_windows_private_temp_fd(tmp_path: pathlib.Path) -> int:
  """Creates `tmp_path` atomically with owner-only DACL and `dwShareMode=0`."""
  advapi32, kernel32 = _get_windows_acl_dlls()
  sid, _, _ = _get_windows_current_user_sid(advapi32, kernel32)
  sd_ptr, _ = _build_windows_sddl_descriptor(
      advapi32, kernel32, f"D:P(A;;FA;;;{sid})", tmp_path
  )
  try:
    sa = _WinSecurityAttributes(
        nLength=ctypes.sizeof(_WinSecurityAttributes),
        lpSecurityDescriptor=sd_ptr.value,
        bInheritHandle=0,
    )
    handle = kernel32.CreateFileW(
        str(tmp_path),
        _WIN_GENERIC_WRITE,
        0,
        ctypes.byref(sa),
        _WIN_CREATE_NEW,
        _WIN_FILE_ATTRIBUTE_NORMAL,
        None,
    )
    if handle in (None, 0, -1, _WIN_INVALID_HANDLE_VALUE):
      raise SecretStoreError(
          f"CreateFileW failed creating private temp file {tmp_path}"
      )
    try:
      import msvcrt as _msvcrt  # pylint: disable=g-import-not-at-top

      open_osfhandle = getattr(_msvcrt, "open_osfhandle")
      fd = int(open_osfhandle(handle, os.O_WRONLY | getattr(os, "O_BINARY", 0)))
    except Exception as exc:
      kernel32.CloseHandle(handle)
      try:
        tmp_path.unlink(missing_ok=True)
      except OSError:
        pass
      raise SecretStoreError(
          f"open_osfhandle failed for {tmp_path}: {exc}"
      ) from exc
    return fd
  finally:
    if sd_ptr.value:
      kernel32.LocalFree(sd_ptr)


def _ensure_private_dir(path: pathlib.Path) -> pathlib.Path:
  """Creates `path` and tightens POSIX mode to `0700` or Windows NTFS ACL."""
  _reject_symlink_or_junction_dir(path, require_exists=False)
  path.mkdir(parents=True, exist_ok=True)
  _reject_symlink_or_junction_dir(path, require_exists=True)
  if os.name != "nt":
    try:
      os.chmod(path, 0o700)
    except OSError:
      pass
  else:
    _harden_windows_dir_acl(path)
  return path


def write_private_bytes(path: pathlib.Path, content: bytes) -> None:
  """Atomically writes `content` to `path` with owner-only `0600` mode."""
  _ensure_private_dir(path.parent)
  if path.is_symlink():
    raise SecretStoreError(
        f"Refusing to overwrite symlinked private file: {path}"
    )
  tmp_path = (
      path.parent / f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
  )
  if os.name == "nt":
    fd = _open_windows_private_temp_fd(tmp_path)
  else:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
      flags |= os.O_NOFOLLOW
    fd = os.open(str(tmp_path), flags, 0o600)
  try:
    with os.fdopen(fd, "wb") as handle:
      handle.write(content)
      handle.flush()
      os.fsync(handle.fileno())
    if os.name != "nt":
      os.chmod(tmp_path, 0o600)
    if os.name == "nt":
      for attempt in range(5):
        try:
          os.replace(tmp_path, path)
          break
        except PermissionError as exc:
          winerr = getattr(exc, "winerror", None)
          if winerr not in (5, 32) or attempt == 4:
            raise
          if winerr == 5:
            with contextlib.suppress(OSError):
              os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
          time.sleep(0.02 * (attempt + 1))
    else:
      os.replace(tmp_path, path)
      os.chmod(path, 0o600)
  except BaseException:
    try:
      tmp_path.unlink(missing_ok=True)
    except OSError:
      pass
    raise


def _derive_keystream(key: bytes, nonce: bytes, length: int) -> bytes:
  """Generates a SHA-256 counter-mode keystream using pure stdlib."""
  chunks: list[bytes] = []
  counter = 0
  total = 0
  while total < length:
    block = hmac.digest(key, nonce + counter.to_bytes(8, "big"), "sha256")
    chunks.append(block)
    total += len(block)
    counter += 1
  return b"".join(chunks)[:length]


def _encrypt_envelope(master_key: bytes, plaintext: bytes) -> dict[str, Any]:
  """Encrypts `plaintext` with encrypt-then-MAC using pure stdlib primitives."""
  enc_key = hmac.digest(master_key, b"gemcad-secret-enc-v1", "sha256")
  mac_key = hmac.digest(master_key, b"gemcad-secret-mac-v1", "sha256")
  nonce = secrets.token_bytes(16)
  stream = _derive_keystream(enc_key, nonce, len(plaintext))
  ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
  tag = hmac.digest(mac_key, b"v1" + nonce + ciphertext, "sha256")
  return {
      "version": 1,
      "alg": "hmac-sha256-ctr-etm",
      "nonce_b64": base64.b64encode(nonce).decode("ascii"),
      "ciphertext_b64": base64.b64encode(ciphertext).decode("ascii"),
      "tag_b64": base64.b64encode(tag).decode("ascii"),
  }


def _decrypt_envelope(master_key: bytes, envelope: object) -> bytes:
  """Authenticates and decrypts an envelope produced by `_encrypt_envelope`."""
  if not isinstance(envelope, Mapping):
    raise SecretStoreError("Encrypted secret envelope must be a JSON object.")
  if envelope.get("version") != 1:
    raise SecretStoreError("Unsupported encrypted secret envelope version.")
  nonce = base64.b64decode(str(envelope["nonce_b64"]), validate=True)
  ciphertext = base64.b64decode(str(envelope["ciphertext_b64"]), validate=True)
  expected_tag = base64.b64decode(str(envelope["tag_b64"]), validate=True)
  enc_key = hmac.digest(master_key, b"gemcad-secret-enc-v1", "sha256")
  mac_key = hmac.digest(master_key, b"gemcad-secret-mac-v1", "sha256")
  actual_tag = hmac.digest(mac_key, b"v1" + nonce + ciphertext, "sha256")
  if not hmac.compare_digest(actual_tag, expected_tag):
    raise SecretStoreError("Secret file authentication check failed.")
  stream = _derive_keystream(enc_key, nonce, len(ciphertext))
  return bytes(a ^ b for a, b in zip(ciphertext, stream))


def _collect_redaction_tokens(
    secret_values: Iterable[str] | Mapping[str, str] | None,
) -> tuple[str, ...]:
  """Expands secret values into raw, URL-encoded, and Base64 redaction forms."""
  if secret_values is None:
    return ()
  raw_iter: Iterable[Any]
  if isinstance(secret_values, Mapping):
    raw_iter = secret_values.values()
  elif isinstance(secret_values, str):
    raw_iter = (secret_values,)
  else:
    raw_iter = secret_values

  tokens: set[str] = set()
  for item in raw_iter:
    if not isinstance(item, str):
      continue
    val = item.strip()
    if not val:
      continue
    tokens.add(val)
    if len(val) >= 6:
      quoted = urllib.parse.quote(val, safe="")
      if quoted != val:
        tokens.add(quoted)
      b64 = base64.b64encode(val.encode("utf-8")).decode("ascii")
      if b64 != val:
        tokens.add(b64)
  return tuple(sorted(tokens, key=len, reverse=True))


def redact_secrets(
    payload: Any,
    secret_values: Iterable[str] | Mapping[str, str] | None = None,
    *,
    replacement: str = "[REDACTED]",
    redact_sensitive_headers: bool = True,
) -> Any:
  """Recursively redacts secret values from strings, dicts, lists, and tuples.

  Args:
    payload: Arbitrary JSON-like payload, string, or exception message.
    secret_values: Iterable or mapping of secret strings to scrub.
    replacement: Replacement marker string.
    redact_sensitive_headers: When True, redacts dict values under sensitive
      HTTP header keys (such as `Authorization`, `X-API-Key`, `Cookie`).

  Returns:
    Deep copy of `payload` with all matching secret tokens scrubbed.
  """
  tokens = _collect_redaction_tokens(secret_values)

  def _scrub_str(text: str) -> str:
    out = text
    for token in tokens:
      if token in out:
        out = out.replace(token, replacement)
    return out

  def _walk(obj: Any) -> Any:
    if isinstance(obj, str):
      return _scrub_str(obj)
    if isinstance(obj, Mapping):
      result: dict[Any, Any] = {}
      for k, v in obj.items():
        clean_k = _scrub_str(k) if isinstance(k, str) else k
        if (
            redact_sensitive_headers
            and isinstance(k, str)
            and k.strip().lower() in SENSITIVE_HEADER_NAMES
            and v not in (None, "")
        ):
          result[clean_k] = replacement
        else:
          result[clean_k] = _walk(v)
      return result
    if isinstance(obj, list):
      return [_walk(item) for item in obj]
    if isinstance(obj, tuple):
      return tuple(_walk(item) for item in obj)
    return obj

  return _walk(payload)


def _quote_macos_security_arg(arg: str) -> str:
  """Quotes a single argument for macOS `security -i` stdin commands.

  Args:
    arg: Raw argument string without CR, LF, or NUL control characters.

  Returns:
    Double-quoted argument with backslashes and double quotes escaped.

  Raises:
    ValueError: If `arg` contains CR, LF, or NUL characters.
  """
  if any(char in arg for char in _MACOS_SECURITY_FORBIDDEN_CHARS):
    raise ValueError(
        "macOS security -i arguments cannot contain CR, LF, or NUL characters."
    )
  escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
  return f'"{escaped}"'


class SecretStore:
  """Cross-OS credential store backed by env overrides and OS keychains."""

  def __init__(
      self,
      *,
      data_dir: str | os.PathLike[str] | None = None,
      service_name: str = KEYCHAIN_SERVICE,
      platform_override: str | None = None,
      os_name_override: str | None = None,
      env: Mapping[str, str] | None = None,
      subprocess_run: (
          Callable[..., subprocess.CompletedProcess[str]] | None
      ) = None,
      which_fn: Callable[[str], str | None] | None = None,
      windows_dpapi_protect: Callable[[bytes], bytes] | None = None,
      windows_dpapi_unprotect: Callable[[bytes], bytes] | None = None,
  ) -> None:
    """Initializes a cross-OS secret store.

    Args:
      data_dir: Explicit `${PLUGIN_DATA}` directory override.
      service_name: Keychain service identifier.
      platform_override: Optional `sys.platform` override for tests.
      os_name_override: Optional `os.name` override for tests.
      env: Optional environment mapping override (defaults to `os.environ`).
      subprocess_run: Optional `subprocess.run` callable for tests.
      which_fn: Optional `shutil.which` callable for tests.
      windows_dpapi_protect: Optional Win32 DPAPI protect callable for tests.
      windows_dpapi_unprotect: Optional Win32 DPAPI unprotect callable for
        tests.
    """
    self._service_name = service_name
    self._platform = (
        sys.platform if platform_override is None else platform_override
    )
    self._os_name = os.name if os_name_override is None else os_name_override
    self._env = env
    self._run = subprocess.run if subprocess_run is None else subprocess_run
    self._which = shutil.which if which_fn is None else which_fn
    self._win_dpapi_protect = (
        windows_dpapi_protect_bytes
        if windows_dpapi_protect is None
        else windows_dpapi_protect
    )
    self._win_dpapi_unprotect = (
        windows_dpapi_unprotect_bytes
        if windows_dpapi_unprotect is None
        else windows_dpapi_unprotect
    )
    self._data_dir = resolve_data_dir(
        data_dir, env=self._active_env(), platform_name=self._platform
    )
    self._secrets_dir = self._data_dir / "secrets"
    self._key_index_path = self._data_dir / "secret_key_index.json"
    self._key_index_lock_path = self._data_dir / ".secret_key_index.lock"

  @contextlib.contextmanager
  def _lock_store(self) -> Iterator[None]:
    """Serializes store & key-index mutations across threads and processes."""
    lock_key = str(self._key_index_lock_path)
    with _KEY_INDEX_THREAD_LOCK:
      held: dict[str, int] = getattr(_KEY_INDEX_LOCK_LOCAL, "held", None) or {}
      _KEY_INDEX_LOCK_LOCAL.held = held
      if held.get(lock_key, 0) > 0:
        held[lock_key] += 1
        try:
          yield
        finally:
          held[lock_key] -= 1
        return
      lock_fd: int | None = None
      locked_mode = ""
      try:
        _ensure_private_dir(self._data_dir)
        lock_fd = os.open(
            self._key_index_lock_path,
            os.O_RDWR | os.O_CREAT,
            0o600,
        )
        if fcntl is not None:
          fcntl.flock(lock_fd, fcntl.LOCK_EX)
          locked_mode = "flock"
        elif msvcrt is not None:
          msvcrt_locking = getattr(msvcrt, "locking", None)
          lk_lock = getattr(msvcrt, "LK_LOCK", None)
          if callable(msvcrt_locking) and lk_lock is not None:
            os.lseek(lock_fd, 0, os.SEEK_SET)
            msvcrt_locking(lock_fd, lk_lock, 1)
            locked_mode = "msvcrt"
      except OSError:
        if lock_fd is not None:
          try:
            os.close(lock_fd)
          except OSError:
            pass
          lock_fd = None
          locked_mode = ""
      held[lock_key] = 1
      try:
        yield
      finally:
        held[lock_key] = max(0, held.get(lock_key, 1) - 1)
        if held[lock_key] == 0:
          held.pop(lock_key, None)
        if lock_fd is not None:
          try:
            if locked_mode == "flock" and fcntl is not None:
              fcntl.flock(lock_fd, fcntl.LOCK_UN)
            elif locked_mode == "msvcrt" and msvcrt is not None:
              msvcrt_locking = getattr(msvcrt, "locking", None)
              lk_unlck = getattr(msvcrt, "LK_UNLCK", None)
              if callable(msvcrt_locking) and lk_unlck is not None:
                os.lseek(lock_fd, 0, os.SEEK_SET)
                msvcrt_locking(lock_fd, lk_unlck, 1)
          except OSError:
            pass
          try:
            os.close(lock_fd)
          except OSError:
            pass

  def _active_env(self) -> Mapping[str, str]:
    return os.environ if self._env is None else self._env

  @property
  def data_dir(self) -> pathlib.Path:
    """Writable `${PLUGIN_DATA}` root directory."""
    return self._data_dir

  @property
  def secrets_dir(self) -> pathlib.Path:
    """Directory used for `.dpapi` blobs or encrypted `0600` Linux fallback."""
    return self._secrets_dir

  @property
  def key_index_path(self) -> pathlib.Path:
    """Path to `${PLUGIN_DATA}/secret_key_index.json` (key names + bindings)."""
    return self._key_index_path

  @staticmethod
  def _normalize_bindings(
      raw_bindings: Any, *, strict: bool
  ) -> dict[str, dict[str, Any]]:
    """Validates and normalizes `bindings` entries for the v2 key index."""
    if not isinstance(raw_bindings, Mapping):
      return {}
    out: dict[str, dict[str, Any]] = {}
    for raw_k, meta in sorted(raw_bindings.items()):
      if not isinstance(raw_k, str) or not isinstance(meta, Mapping):
        continue
      raw_origin = meta.get("allowed_origin")
      if not isinstance(raw_origin, str) or not raw_origin.strip():
        continue
      try:
        norm_k = normalize_secret_key(raw_k)
        norm_origin = normalize_origin(raw_origin)
      except ValueError:
        if strict:
          raise
        continue
      out[norm_k] = {
          "allowed_origin": norm_origin,
          "bound_at": _coerce_timestamp(meta.get("bound_at")),
      }
    return out

  def _read_key_index_data(
      self,
      *,
      strict: bool = False,
  ) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """Reads non-secret stored key names and origin bindings (v1 & v2)."""
    if not self._key_index_path.is_file():
      return [], {}
    try:
      raw = json.loads(self._key_index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
      if strict:
        raise SecretStoreError(
            "Failed to read or parse secret key index."
        ) from exc
      return [], {}
    if not isinstance(raw, Mapping):
      if strict:
        raise SecretStoreError("Invalid secret key index format.")
      return [], {}
    entries = raw.get("keys")
    keys: set[str] = set()
    if isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
      for item in entries:
        if isinstance(item, str):
          try:
            keys.add(normalize_secret_key(item))
          except ValueError:
            continue
    return sorted(keys), self._normalize_bindings(
        raw.get("bindings"), strict=False
    )

  def _read_key_index(self) -> list[str]:
    """Reads non-secret stored key names without creating files on disk."""
    keys, _ = self._read_key_index_data()
    return keys

  def _write_key_index_data(
      self,
      keys: Iterable[str],
      bindings: Mapping[str, Mapping[str, Any]],
      *,
      strict: bool = False,
  ) -> None:
    """Atomically writes v2 key names and origin bindings with `0600` mode."""
    normalized_keys = sorted(
        {normalize_secret_key(k) for k in keys if str(k).strip()}
    )
    normalized_bindings = self._normalize_bindings(bindings, strict=True)
    if not normalized_keys and not normalized_bindings:
      try:
        self._key_index_path.unlink(missing_ok=True)
      except OSError as exc:
        if strict:
          raise SecretStoreError(
              "Failed to remove empty secret key index."
          ) from exc
      return
    payload = (
        json.dumps(
            {
                "version": 2,
                "keys": normalized_keys,
                "bindings": normalized_bindings,
            },
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )
    try:
      write_private_bytes(self._key_index_path, payload.encode("utf-8"))
    except OSError as exc:
      if strict:
        raise SecretStoreError(
            "Failed to persist secret origin binding metadata."
        ) from exc

  def _record_key_in_index(
      self,
      norm_key: str,
      *,
      allowed_origin: str | None = None,
      strict: bool = False,
  ) -> None:
    """Records `norm_key` and optional `allowed_origin` in the v2 key index."""
    with self._lock_store():
      keys, bindings = self._read_key_index_data(strict=True)
      existing = set(keys)
      changed = norm_key not in existing
      existing.add(norm_key)
      if allowed_origin is not None:
        norm_origin = normalize_origin(allowed_origin)
        bindings[norm_key] = {
            "allowed_origin": norm_origin,
            "bound_at": round(time.time(), 3),
        }
        changed = True
      if changed:
        self._write_key_index_data(existing, bindings, strict=strict)

  def _remove_key_from_index(self, norm_key: str) -> None:
    """Removes `norm_key` and any bound origin from the v2 key index."""
    with self._lock_store():
      keys, bindings = self._read_key_index_data(strict=True)
      existing = set(keys)
      changed = False
      if norm_key in existing:
        existing.discard(norm_key)
        changed = True
      if norm_key in bindings:
        bindings.pop(norm_key, None)
        changed = True
      if changed:
        self._write_key_index_data(existing, bindings)

  def _is_windows(self) -> bool:
    return self._os_name == "nt" or self._platform.startswith("win")

  def _is_macos(self) -> bool:
    return not self._is_windows() and self._platform == "darwin"

  def _macos_security_bin(self) -> str | None:
    if os.path.isfile("/usr/bin/security") or self._platform == "darwin":
      found = self._which("/usr/bin/security") or self._which("security")
      if found:
        return found
      if os.path.isfile("/usr/bin/security"):
        return "/usr/bin/security"
    return None

  def _linux_secret_tool_bin(self) -> str | None:
    return self._which("secret-tool")

  def backend_info(self) -> dict[str, Any]:
    """Describes the active credential backend without exposing secrets."""
    if self._is_macos():
      sec_bin = self._macos_security_bin()
      backend = "macos_keychain" if sec_bin else "file_0600_encrypted"
    elif self._is_windows():
      backend = "windows_dpapi"
    else:
      backend = (
          "linux_libsecret"
          if self._linux_secret_tool_bin()
          else "file_0600_encrypted"
      )
    return {
        "backend": backend,
        "service": self._service_name,
        "env_prefix": ENV_SECRET_PREFIX,
        "data_dir": str(self._data_dir),
        "secrets_dir": str(self._secrets_dir),
    }

  def _dpapi_path(self, norm_key: str) -> pathlib.Path:
    return self._secrets_dir / f"{norm_key}.dpapi"

  def _file_fallback_path(self, norm_key: str) -> pathlib.Path:
    return self._secrets_dir / f"{norm_key}.sec.json"

  def _file_master_key_path(self) -> pathlib.Path:
    return self._secrets_dir / ".master.key"

  def _get_or_create_file_master_key(self) -> bytes:
    """Returns the file-backend master key, creating it exactly once.

    Publishes a freshly generated key with an exclusive hard link so concurrent
    first-time writers converge on a single key instead of the last writer
    silently replacing a key that already encrypted another secret.

    Returns:
      Raw `_MASTER_KEY_BYTES`-byte master key.

    Raises:
      SecretStoreError: If the master key file is unreadable, is not valid
        base64, or does not decode to exactly `_MASTER_KEY_BYTES` bytes.
    """
    key_path = self._file_master_key_path()
    if not key_path.is_file():
      tmp_key_path = key_path.with_name(
          f"{key_path.name}.new.{os.getpid()}.{secrets.token_hex(4)}"
      )
      write_private_bytes(
          tmp_key_path,
          base64.b64encode(secrets.token_bytes(_MASTER_KEY_BYTES)) + b"\n",
      )
      try:
        os.link(tmp_key_path, key_path)
      except FileExistsError:
        pass  # Another writer published first; adopt its key below.
      except OSError as exc:
        if exc.errno not in _HARD_LINK_UNSUPPORTED_ERRNOS:
          raise SecretStoreError(
              "Failed to publish secret master key file."
          ) from exc
        # Filesystems without hard links fall back to a non-exclusive publish.
        try:
          os.replace(tmp_key_path, key_path)
        except OSError as replace_exc:
          raise SecretStoreError(
              "Failed to publish secret master key file."
          ) from replace_exc
      finally:
        tmp_key_path.unlink(missing_ok=True)
    try:
      key_stat = key_path.stat()
      if not stat.S_ISREG(key_stat.st_mode):
        raise SecretStoreError("Secret master key file is unreadable.")
      if os.name != "nt" and stat.S_IMODE(key_stat.st_mode) & 0o077:
        os.chmod(key_path, 0o600)
      raw_key = key_path.read_bytes().strip()
    except OSError as exc:
      raise SecretStoreError("Secret master key file is unreadable.") from exc
    try:
      key_bytes = base64.b64decode(raw_key, validate=True)
    except ValueError as exc:
      raise SecretStoreError(
          "Secret master key file is not valid base64."
      ) from exc
    if len(key_bytes) != _MASTER_KEY_BYTES:
      raise SecretStoreError(
          f"Secret master key file must decode to {_MASTER_KEY_BYTES} bytes,"
          f" got {len(key_bytes)}."
      )
    return key_bytes

  def _file_set(self, norm_key: str, value: str) -> None:
    master_key = self._get_or_create_file_master_key()
    env_payload = _encrypt_envelope(master_key, value.encode("utf-8"))
    raw = (json.dumps(env_payload, sort_keys=True) + "\n").encode("utf-8")
    write_private_bytes(self._file_fallback_path(norm_key), raw)

  def _file_get(self, norm_key: str) -> str | None:
    """Reads and decrypts a secret from the encrypted file fallback.

    Args:
      norm_key: Normalized secret key.

    Returns:
      Decrypted secret string, or `None` if no stored file exists.

    Raises:
      SecretStoreError: If reading or decrypting the secret file fails.
    """
    sec_path = self._file_fallback_path(norm_key)
    if not sec_path.is_file():
      return None
    if os.name != "nt":
      mode = stat.S_IMODE(sec_path.stat().st_mode)
      if mode & 0o077:
        os.chmod(sec_path, 0o600)
    try:
      envelope = json.loads(sec_path.read_text(encoding="utf-8"))
      master_key = self._get_or_create_file_master_key()
      plaintext = _decrypt_envelope(master_key, envelope)
      return plaintext.decode("utf-8")
    except (OSError, ValueError, KeyError, SecretStoreError) as exc:
      raise SecretStoreError(
          f"Failed to read stored secret for key {norm_key!r}."
      ) from exc

  def _file_delete(self, norm_key: str) -> bool:
    sec_path = self._file_fallback_path(norm_key)
    if sec_path.is_file():
      sec_path.unlink(missing_ok=True)
      return True
    return False

  def _windows_dpapi_set(self, norm_key: str, value: str) -> None:
    """Encrypts and stores a secret using in-process Windows DPAPI (`ctypes`).

    Args:
      norm_key: Normalized secret key.
      value: Plaintext secret value to encrypt and persist.

    Raises:
      SecretStoreError: If Win32 DPAPI encryption fails.
    """
    try:
      encrypted = self._win_dpapi_protect(value.encode("utf-8"))
    except OSError as exc:
      raise SecretStoreError(
          f"Windows DPAPI encryption failed for key {norm_key!r}."
      ) from exc
    if not encrypted:
      raise SecretStoreError(
          "Windows DPAPI encryption returned empty output for key"
          f" {norm_key!r}."
      )
    blob_b64 = base64.b64encode(encrypted).decode("ascii")
    write_private_bytes(
        self._dpapi_path(norm_key), (blob_b64 + "\n").encode("ascii")
    )

  def _windows_dpapi_get(self, norm_key: str) -> str | None:
    """Reads and decrypts a secret stored with in-process Windows DPAPI.

    Args:
      norm_key: Normalized secret key.

    Returns:
      Decrypted secret string, or `None` if no DPAPI blob is present.

    Raises:
      SecretStoreError: If Win32 DPAPI decryption fails or stored data has
        invalid base64/UTF-8 content.
    """
    dpapi_path = self._dpapi_path(norm_key)
    if not dpapi_path.is_file():
      return None
    blob_b64 = dpapi_path.read_text(encoding="ascii").strip()
    if not blob_b64:
      return None
    try:
      raw_blob = base64.b64decode(blob_b64, validate=True)
    except ValueError as exc:
      raise SecretStoreError(
          "Windows DPAPI decryption returned invalid payload for key"
          f" {norm_key!r}."
      ) from exc
    try:
      decrypted = self._win_dpapi_unprotect(raw_blob)
    except OSError as exc:
      raise SecretStoreError(
          f"Windows DPAPI decryption failed for key {norm_key!r}."
      ) from exc
    if not decrypted:
      raise SecretStoreError(
          "Windows DPAPI decryption returned empty output for key"
          f" {norm_key!r}."
      )
    try:
      return decrypted.decode("utf-8")
    except UnicodeDecodeError as exc:
      raise SecretStoreError(
          "Windows DPAPI decryption returned invalid payload for key"
          f" {norm_key!r}."
      ) from exc

  def _windows_dpapi_delete(self, norm_key: str) -> bool:
    dpapi_path = self._dpapi_path(norm_key)
    if dpapi_path.is_file():
      dpapi_path.unlink(missing_ok=True)
      return True
    return False

  def _macos_keychain_set(
      self, sec_bin: str, norm_key: str, value: str
  ) -> bool:
    """Stores a secret in macOS Keychain via `security -i` over stdin.

    Feeds `add-generic-password` over stdin so secret values never appear in
    process `argv`.

    Args:
      sec_bin: Resolved path to the macOS `security` binary.
      norm_key: Normalized secret key.
      value: Plaintext secret value to persist.

    Returns:
      True when `security -i` succeeds without error output, or False if the
      value cannot be safely framed on stdin or the command fails.
    """
    try:
      stdin_command = (
          "add-generic-password -U "
          f"-s {_quote_macos_security_arg(self._service_name)} "
          f"-a {_quote_macos_security_arg(norm_key)} "
          f"-w {_quote_macos_security_arg(value)}\n"
      )
    except ValueError:
      return False
    try:
      proc = self._run(
          [sec_bin, "-i"],
          input=stdin_command,
          capture_output=True,
          text=True,
          encoding="utf-8",
          timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
          check=False,
      )
    except (OSError, subprocess.SubprocessError):
      return False
    if proc.returncode != 0:
      return False
    stderr_lower = (proc.stderr or "").lower()
    return "security:" not in stderr_lower and "error" not in stderr_lower

  def set_secret(
      self,
      key: str,
      value: str,
      *,
      allowed_origin: str | None = None,
  ) -> dict[str, Any]:
    """Stores a secret in the active native OS backend (never in config JSON).

    Args:
      key: Logical secret key.
      value: Secret string to persist.
      allowed_origin: Optional canonical origin (`scheme://host[:port]`) to bind
        this secret to in `${PLUGIN_DATA}/secret_key_index.json`.

    Returns:
      Metadata dict (`stored`, `key`, `backend`, `env_override_var`, and
      `allowed_origin` when provided) with zero secret material.

    Raises:
      ValueError: If `key` is invalid, `value` is empty, or `allowed_origin` is
        malformed.
      SecretStoreError: If persistence fails.
    """
    norm_key = normalize_secret_key(key)
    if not isinstance(value, str) or not value:
      raise ValueError("Secret value must be a non-empty string.")
    norm_origin = (
        normalize_origin(allowed_origin) if allowed_origin is not None else None
    )

    with self._lock_store():
      prev_keys, prev_bindings = self._read_key_index_data(strict=True)
      self._record_key_in_index(
          norm_key,
          allowed_origin=norm_origin,
          strict=norm_origin is not None,
      )
      try:
        backend_used: str
        if self._is_macos():
          sec_bin = self._macos_security_bin()
          if sec_bin and self._macos_keychain_set(sec_bin, norm_key, value):
            self._file_delete(norm_key)
            backend_used = "macos_keychain"
          else:
            self._file_set(norm_key, value)
            if sec_bin:
              self._macos_keychain_delete(sec_bin, norm_key)
            backend_used = "file_0600_encrypted"
        elif self._is_windows():
          self._windows_dpapi_set(norm_key, value)
          backend_used = "windows_dpapi"
        else:
          st_bin = self._linux_secret_tool_bin()
          stored_in_libsecret = False
          if st_bin:
            try:
              proc = self._run(
                  [
                      st_bin,
                      "store",
                      "--label",
                      f"GemCAD {norm_key}",
                      "service",
                      self._service_name,
                      "account",
                      norm_key,
                  ],
                  input=value,
                  capture_output=True,
                  text=True,
                  encoding="utf-8",
                  timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
                  check=False,
              )
              stored_in_libsecret = proc.returncode == 0
            except (OSError, subprocess.SubprocessError):
              stored_in_libsecret = False
          if stored_in_libsecret:
            self._file_delete(norm_key)
            backend_used = "linux_libsecret"
          else:
            self._file_set(norm_key, value)
            if st_bin:
              self._linux_libsecret_delete(st_bin, norm_key)
            backend_used = "file_0600_encrypted"
      except BaseException:
        self._write_key_index_data(prev_keys, prev_bindings, strict=False)
        raise

      result: dict[str, Any] = {
          "stored": True,
          "key": norm_key,
          "backend": backend_used,
          "env_override_var": env_var_name(norm_key),
      }
      if norm_origin is not None:
        result["allowed_origin"] = norm_origin
      return result

  def get_allowed_origin(self, key: str) -> str | None:
    """Returns the user-approved canonical origin bound to `key`, or `None`."""
    norm_key = normalize_secret_key(key)
    _, bindings = self._read_key_index_data()
    entry = bindings.get(norm_key)
    if not entry:
      return None
    origin = entry.get("allowed_origin")
    return str(origin) if isinstance(origin, str) and origin else None

  def verify_origin_binding(self, key: str, target_url: str) -> bool:
    """Returns True if `key` is bound to the canonical origin of `target_url`."""
    try:
      norm_key = normalize_secret_key(key)
      target_origin = origin_from_url(target_url)
    except ValueError:
      return False
    bound_origin = self.get_allowed_origin(norm_key)
    return bool(bound_origin) and bound_origin == target_origin

  def has_env_override(self, key: str) -> bool:
    """Returns True if `key` is currently supplied via `GEMCAD_SECRET_*` env."""
    try:
      norm_key = normalize_secret_key(key)
    except ValueError:
      return False
    return bool(self._active_env().get(env_var_name(norm_key)))

  def _get_stored_secret(self, norm_key: str) -> str | None:
    """Reads a persisted secret from OS keychain/file storage (no env check)."""
    if self._is_macos():
      sec_bin = self._macos_security_bin()
      if sec_bin:
        try:
          proc = self._run(
              [
                  sec_bin,
                  "find-generic-password",
                  "-s",
                  self._service_name,
                  "-a",
                  norm_key,
                  "-w",
              ],
              capture_output=True,
              text=True,
              encoding="utf-8",
              timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
              check=False,
          )
          if proc.returncode == 0:
            return proc.stdout.rstrip("\r\n")
        except (OSError, subprocess.SubprocessError):
          pass
      return self._file_get(norm_key)

    if self._is_windows():
      return self._windows_dpapi_get(norm_key)

    st_bin = self._linux_secret_tool_bin()
    if st_bin:
      try:
        proc = self._run(
            [
                st_bin,
                "lookup",
                "service",
                self._service_name,
                "account",
                norm_key,
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout:
          return proc.stdout.rstrip("\r\n")
      except (OSError, subprocess.SubprocessError):
        pass
    return self._file_get(norm_key)

  def get_secret(self, key: str) -> str | None:
    """Resolves a secret via env override first, then native OS keychain."""
    norm_key = normalize_secret_key(key)
    env_key = env_var_name(norm_key)
    env_val = self._active_env().get(env_key)
    if env_val:
      return str(env_val)
    return self._get_stored_secret(norm_key)

  def has_stored_secret(self, key: str) -> bool:
    """Returns True if `key` is persisted in the OS keychain or encrypted file."""
    try:
      norm_key = normalize_secret_key(key)
      if self._is_windows():
        return self._dpapi_path(norm_key).is_file()
      if self._file_fallback_path(norm_key).is_file():
        return True
      return bool(self._get_stored_secret(norm_key))
    except (ValueError, SecretStoreError):
      return False

  def has_secret(self, key: str) -> bool:
    """Returns True if a secret value is available for `key`."""
    try:
      val = self.get_secret(key)
    except (ValueError, SecretStoreError):
      return False
    return bool(val)

  def _macos_keychain_delete(self, sec_bin: str, norm_key: str) -> bool:
    """Deletes `norm_key` from the macOS Keychain if present."""
    try:
      proc = self._run(
          [
              sec_bin,
              "delete-generic-password",
              "-s",
              self._service_name,
              "-a",
              norm_key,
          ],
          capture_output=True,
          text=True,
          encoding="utf-8",
          timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
          check=False,
      )
      return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
      return False

  def _linux_libsecret_delete(self, st_bin: str, norm_key: str) -> bool:
    """Deletes `norm_key` from Linux `libsecret` if present."""
    try:
      proc = self._run(
          [
              st_bin,
              "clear",
              "service",
              self._service_name,
              "account",
              norm_key,
          ],
          capture_output=True,
          text=True,
          encoding="utf-8",
          timeout=_DEFAULT_SUBPROCESS_TIMEOUT_S,
          check=False,
      )
      return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
      return False

  def _delete_backend_secret(self, norm_key: str) -> bool:
    """Deletes `norm_key` from the active OS keychain and local file store."""
    deleted = False
    if self._is_macos():
      sec_bin = self._macos_security_bin()
      if sec_bin:
        deleted = self._macos_keychain_delete(sec_bin, norm_key) or deleted
      return self._file_delete(norm_key) or deleted
    if self._is_windows():
      return self._windows_dpapi_delete(norm_key)
    st_bin = self._linux_secret_tool_bin()
    if st_bin:
      deleted = self._linux_libsecret_delete(st_bin, norm_key) or deleted
    return self._file_delete(norm_key) or deleted

  def delete_secret(self, key: str) -> bool:
    """Deletes a persisted secret from the native OS backend and file store."""
    norm_key = normalize_secret_key(key)
    with self._lock_store():
      # Fail closed on unreadable/corrupt index before mutating stored state.
      self._read_key_index_data(strict=True)
      deleted = self._delete_backend_secret(norm_key)
      self._remove_key_from_index(norm_key)
      return deleted

  def list_stored_file_keys(self) -> list[str]:
    """Lists secret keys present in `${PLUGIN_DATA}/secrets/` (no values)."""
    if not self._secrets_dir.is_dir():
      return []
    keys: list[str] = []
    for entry in sorted(self._secrets_dir.iterdir()):
      if not entry.is_file():
        continue
      if entry.name.endswith(".sec.json"):
        keys.append(entry.name[: -len(".sec.json")])
      elif entry.name.endswith(".dpapi"):
        keys.append(entry.name[: -len(".dpapi")])
    return keys

  def list_keys(
      self, *, extra_keys: Sequence[str] = ()
  ) -> list[dict[str, Any]]:
    """Lists known secret keys and redacted availability status (zero values).

    Unions keys tracked in `secret_key_index.json`, keys stored on disk under
    `${PLUGIN_DATA}/secrets/`, and any caller-supplied `extra_keys`.

    Args:
      extra_keys: Optional additional logical secret keys to inspect.

    Returns:
      Sorted list of metadata dicts (`key`, `configured`, `stored`,
      `env_override_active`, `env_override_var`, `backend`, `allowed_origin`).
    """
    indexed_keys, bindings = self._read_key_index_data()
    candidates: set[str] = set(indexed_keys) | set(bindings.keys())
    for file_key in self.list_stored_file_keys():
      try:
        candidates.add(normalize_secret_key(file_key))
      except ValueError:
        continue
    for extra in extra_keys:
      if not isinstance(extra, str) or not extra.strip():
        continue
      candidates.add(normalize_secret_key(extra))

    backend_name = str(self.backend_info().get("backend") or "")
    env = self._active_env()
    out: list[dict[str, Any]] = []
    for norm_key in sorted(candidates):
      env_key = env_var_name(norm_key)
      env_active = bool(str(env.get(env_key) or "").strip())
      stored = self.has_stored_secret(norm_key)
      binding = bindings.get(norm_key)
      allowed_origin = (
          str(binding.get("allowed_origin") or "") if binding else ""
      )
      out.append({
          "key": norm_key,
          "configured": env_active or stored,
          "stored": stored,
          "env_override_active": env_active,
          "env_override_var": env_key,
          "backend": backend_name,
          "allowed_origin": allowed_origin,
      })
    return out

  def clear_all(self, *, extra_keys: Sequence[str] = ()) -> dict[str, Any]:
    """Deletes all persisted secrets tracked by this store (user deletion).

    Removes every indexed or file-backed secret from the native OS keychain /
    DPAPI / `libsecret` / encrypted file store, clears the key index, and
    removes the file-backend `.master.key` once no encrypted files remain.

    Args:
      extra_keys: Optional additional logical keys to include in deletion.

    Returns:
      Redacted deletion summary (`cleared`, `deleted_keys`, `deleted_count`,
      `backend`).
    """
    with self._lock_store():
      indexed_keys, bindings = self._read_key_index_data()
      targets: set[str] = set(indexed_keys) | set(bindings.keys())
      for file_key in self.list_stored_file_keys():
        try:
          targets.add(normalize_secret_key(file_key))
        except ValueError:
          continue
      for extra in extra_keys:
        if isinstance(extra, str) and extra.strip():
          targets.add(normalize_secret_key(extra))

      deleted_keys: list[str] = []
      for norm_key in sorted(targets):
        if self._delete_backend_secret(norm_key):
          deleted_keys.append(norm_key)

      post_keys, post_bindings = self._read_key_index_data()
      remaining_keys = set(post_keys) - targets
      remaining_bindings = {
          k: v for k, v in post_bindings.items() if k not in targets
      }
      self._write_key_index_data(remaining_keys, remaining_bindings)
      if not self.list_stored_file_keys():
        master_key_path = self._file_master_key_path()
        try:
          master_key_path.unlink(missing_ok=True)
        except OSError:
          pass
      return {
          "cleared": True,
          "deleted_keys": deleted_keys,
          "deleted_count": len(deleted_keys),
          "backend": str(self.backend_info().get("backend") or ""),
      }


def get_secret(
    key: str, *, data_dir: str | os.PathLike[str] | None = None
) -> str | None:
  """Module-level convenience wrapper for `SecretStore.get_secret`."""
  return SecretStore(data_dir=data_dir).get_secret(key)


def set_secret(
    key: str,
    value: str,
    *,
    allowed_origin: str | None = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
  """Module-level convenience wrapper for `SecretStore.set_secret`."""
  return SecretStore(data_dir=data_dir).set_secret(
      key, value, allowed_origin=allowed_origin
  )


def get_allowed_origin(
    key: str, *, data_dir: str | os.PathLike[str] | None = None
) -> str | None:
  """Module-level convenience wrapper for `SecretStore.get_allowed_origin`."""
  return SecretStore(data_dir=data_dir).get_allowed_origin(key)


def verify_origin_binding(
    key: str,
    target_url: str,
    *,
    data_dir: str | os.PathLike[str] | None = None,
) -> bool:
  """Convenience wrapper for `SecretStore.verify_origin_binding`."""
  return SecretStore(data_dir=data_dir).verify_origin_binding(key, target_url)


def delete_secret(
    key: str, *, data_dir: str | os.PathLike[str] | None = None
) -> bool:
  """Module-level convenience wrapper for `SecretStore.delete_secret`."""
  return SecretStore(data_dir=data_dir).delete_secret(key)


def list_secrets(
    *,
    extra_keys: Sequence[str] = (),
    data_dir: str | os.PathLike[str] | None = None,
) -> list[dict[str, Any]]:
  """Module-level convenience wrapper for `SecretStore.list_keys`."""
  return SecretStore(data_dir=data_dir).list_keys(extra_keys=extra_keys)


def clear_all_secrets(
    *,
    extra_keys: Sequence[str] = (),
    data_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
  """Module-level convenience wrapper for `SecretStore.clear_all`."""
  return SecretStore(data_dir=data_dir).clear_all(extra_keys=extra_keys)
