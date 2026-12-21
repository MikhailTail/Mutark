"""External-safe pure-stdlib transport & port helpers (Layer 0/1)."""

from __future__ import annotations

from collections.abc import Sequence
import os
import shutil
import struct
import sys
import time
from typing import Any

UPLINK_PROTOCOL_VERSION = "external-1.0"


def unbiased_working_clock_s() -> float:
  """Returns awake-only monotonic seconds (excluding Windows sleep/hibernate)."""
  if os.name == "nt":
    try:
      import ctypes  # pylint: disable=g-import-not-at-top

      ticks = ctypes.c_uint64(0)
      if ctypes.windll.kernel32.QueryUnbiasedInterruptTime(  # type: ignore[attr-defined]
          ctypes.byref(ticks)
      ):
        return float(ticks.value) / 10_000_000.0
    except (AttributeError, OSError):
      pass
  return time.monotonic()


_PE_64BIT_MACHINES: frozenset[int] = frozenset({0x8664, 0xAA64})
_WINDOWS_PYTHON_VERSIONS: tuple[str, ...] = (
    "315",
    "314",
    "313",
    "312",
    "311",
    "310",
)

SERVICE_PREFERRED_PORTS: dict[str, tuple[int, ...]] = {
    "solidworks": (8766, 8767, 8768, 8769),
    "nx": (8776, 8777, 8778, 8779),
    "allegro": (8786, 8787, 8788, 8789),
    "creo": (8796, 8797, 8798, 8799),
    "autodesk": (8816, 8817, 8818, 8819),
    "catia": (9850, 9851, 9852, 9853),
    "fusion_mcp": (27182,),
}


def windows_hosts_match(left: str, right: str) -> bool:
  a = (left or "").strip().lower().split(".", 1)[0]
  b = (right or "").strip().lower().split(".", 1)[0]
  return bool(a and b and a == b)


def is_windows_store_python_stub(path: str) -> bool:
  """Returns True when `path` points to a Microsoft Store WindowsApps alias."""
  normalized = (path or "").replace("/", "\\").lower()
  return "\\windowsapps\\" in normalized


def is_64bit_windows_executable(path: str) -> bool:
  """Returns True for 64-bit Windows PE binaries or non-empty non-PE scripts.

  Args:
    path: Filesystem path to the candidate Python executable.

  Returns:
    False when the file is missing, empty (0-byte Store stub), a 32-bit PE
    executable, or a truncated/corrupt `MZ` PE binary; True for 64-bit PE
    executables (`AMD64`/`ARM64`) and non-empty non-PE scripts.
  """
  try:
    with open(path, "rb") as f:
      header = f.read(64)
      if not header:
        return False
      if header[:2] != b"MZ":
        return True
      if len(header) < 64:
        return False
      pe_offset = struct.unpack_from("<I", header, 0x3C)[0]
      f.seek(pe_offset)
      pe_sig_and_machine = f.read(6)
      if len(pe_sig_and_machine) < 6 or pe_sig_and_machine[:4] != b"PE\x00\x00":
        return False
      machine = struct.unpack_from("<H", pe_sig_and_machine, 4)[0]
      return machine in _PE_64BIT_MACHINES
  except (OSError, ValueError, OverflowError, struct.error):
    return False


def _iter_windows_python_candidates() -> list[str]:
  """Builds an ordered list of candidate Windows Python executable paths."""
  candidates: list[str] = []
  env_py = os.environ.get("GEMCAD_PYTHON", "").strip()
  if env_py:
    candidates.append(env_py)
  if sys.executable and struct.calcsize("P") == 8:
    candidates.append(sys.executable)
  for cmd in ("python", "python3"):
    found = shutil.which(cmd)
    if found:
      candidates.append(found)
  local_app = os.environ.get("LOCALAPPDATA", "").strip()
  program_files = (
      os.environ.get("ProgramFiles", "").strip()
      or os.environ.get("PROGRAMFILES", "").strip()
  )
  user_profile = os.environ.get("USERPROFILE", "").strip()
  for ver in _WINDOWS_PYTHON_VERSIONS:
    if local_app:
      candidates.append(
          os.path.join(
              local_app, "Programs", "Python", f"Python{ver}", "python.exe"
          )
      )
    if program_files:
      candidates.append(
          os.path.join(program_files, f"Python{ver}", "python.exe")
      )
    candidates.append(os.path.join(f"C:\\Python{ver}", "python.exe"))
  if user_profile:
    candidates.append(
        os.path.join(
            user_profile, "scoop", "apps", "python", "current", "python.exe"
        )
    )
  return candidates


def discover_windows_python(
    require_windowless: bool = False,
    *,
    os_name: str | None = None,
) -> str:
  """Discovers a real 64-bit Windows Python executable, skipping Store stubs.

  Args:
    require_windowless: When True, prefers a sibling `pythonw.exe` if present.
    os_name: Optional `os.name` override for testing.

  Returns:
    Path to a valid 64-bit Windows Python executable, or `""` if unavailable.
  """
  eff_os = os.name if os_name is None else os_name
  if eff_os != "nt":
    return ""
  seen: set[str] = set()
  for raw_cand in _iter_windows_python_candidates():
    cand = (raw_cand or "").strip()
    if not cand:
      continue
    key = cand.replace("/", "\\").lower()
    if key in seen:
      continue
    seen.add(key)
    if is_windows_store_python_stub(cand):
      continue
    if require_windowless:
      pyw_cand = os.path.join(os.path.dirname(cand), "pythonw.exe")
      if (
          not is_windows_store_python_stub(pyw_cand)
          and os.path.isfile(pyw_cand)
          and is_64bit_windows_executable(pyw_cand)
      ):
        return os.path.abspath(pyw_cand)
    if os.path.isfile(cand) and is_64bit_windows_executable(cand):
      return os.path.abspath(cand)
  return ""


def get_active_uplink_state(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
  """Returns None because the corporate uplink broker is disabled externally."""
  del args, kwargs
  return None


def select_broker_windows_host(*args: Any, **kwargs: Any) -> bool:
  """Returns False because no corporate uplink broker runs externally."""
  del args, kwargs
  return False


def ensure_linux_uplink_broker_daemon(
    *args: Any, **kwargs: Any
) -> dict[str, Any]:
  """Reports that the corporate Linux uplink broker is not applicable."""
  del args, kwargs
  return {"ok": False, "status": "not_applicable_external"}


def resolve_linux_service_ports(
    service: str = "",
    fallback_ports: Sequence[int] | None = None,
    **kwargs: Any,
) -> tuple[int, ...]:
  """Returns caller `fallback_ports` (or preferred ports when omitted)."""
  if fallback_ports is not None:
    if isinstance(fallback_ports, (str, bytes)):
      raise TypeError(
          "fallback_ports must be a sequence of port integers, not str/bytes."
      )
    return tuple(int(port) for port in fallback_ports)
  service_key = (
      str(service or "").strip()
      or str(kwargs.get("service_name") or "").strip()
  )
  return SERVICE_PREFERRED_PORTS.get(service_key.lower(), (8766,))


def resolve_ssh_linux_host(*args: Any, **kwargs: Any) -> str:
  """Returns an empty host string because corporate uplink SSH is disabled."""
  del args, kwargs
  return ""


def detect_prohibited_reverse_ssh_ports(*args: Any, **kwargs: Any) -> list[int]:
  """Returns an empty list because corporate reverse-SSH rules do not apply."""
  del args, kwargs
  return []


def run_powershell_via_uplink(
    *args: Any, **kwargs: Any
) -> dict[str, Any] | None:
  """Returns None so callers fall back to direct/SSH transport externally."""
  del args, kwargs
  return None


def run_python_via_uplink(*args: Any, **kwargs: Any) -> dict[str, Any] | None:
  """Returns None so callers fall back to direct/SSH transport externally."""
  del args, kwargs
  return None


def deploy_daemon_via_uplink(
    *args: Any, **kwargs: Any
) -> dict[str, Any] | None:
  """Returns None so callers fall back to direct/SSH transport externally."""
  del args, kwargs
  return None
