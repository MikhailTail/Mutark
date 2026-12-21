"""Windows LTspice batch execution helper for `altium_adapter.py`."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import sys
import tempfile
from typing import Any

_MAX_LOG_BYTES = 4 * 1024 * 1024
_MAX_RAW_BYTES = 8 * 1024 * 1024
_WINDOWS_RESERVED_DEVICE_NAMES = frozenset({
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})


def _validate_single_filename(raw_name: Any) -> str:
  """Validates that `raw_name` is a safe single local staging filename."""
  raw_str = str(raw_name or "")
  name = raw_str.strip()
  stem = name.split(".", 1)[0].upper()
  if (
      not name
      or raw_str != name
      or "/" in name
      or "\\" in name
      or ":" in name
      or name in (".", "..")
      or name.endswith(".")
      or stem in _WINDOWS_RESERVED_DEVICE_NAMES
  ):
    raise ValueError(f"Invalid LTspice staging filename: {raw_name!r}")
  return name


def _safe_abs_env_root(var_name: str, default: str = "") -> str:
  """Returns an absolute non-UNC root from `os.environ`, or empty string."""
  raw = os.environ.get(var_name, default).strip()
  if not raw:
    return ""
  if raw[:2] in ("\\\\", "//", "\\/", "/\\"):
    return ""
  if os.name == "nt":
    if not (
        len(raw) >= 3
        and raw[0].isalpha()
        and raw[1] == ":"
        and raw[2] in ("\\", "/")
    ):
      return ""
  elif not os.path.isabs(raw):
    return ""
  return raw


def _discover_ltspice_candidates() -> list[str]:
  """Builds candidate LTspice executable paths from absolute env roots only."""
  local_app = _safe_abs_env_root("LOCALAPPDATA")
  prog = _safe_abs_env_root("ProgramFiles", r"C:\Program Files")
  cands: list[str] = []
  if local_app:
    cands.append(
        os.path.join(local_app, "Programs", "ADI", "LTspice", "LTspice.exe")
    )
  if prog:
    cands.extend([
        os.path.join(prog, "ADI", "LTspice", "LTspice.exe"),
        os.path.join(prog, "LTC", "LTspiceXVII", "XVIIx64.exe"),
        os.path.join(prog, "LTC", "LTspiceXVII", "XVIIx86.exe"),
    ])
  return cands


def main(cfg: dict[str, Any]) -> None:
  """Stages input netlist, runs LTspice `-b`, and prints base64 results JSON."""
  os.environ["PYTHONUTF8"] = "1"
  if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
  if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

  cands = _discover_ltspice_candidates()
  exe = next((c for c in cands if c and os.path.isfile(c)), "")
  if not exe:
    print(
        json.dumps({
            "status": "solver_unavailable",
            "error": "LTspice.exe / XVIIx64.exe not found on Windows",
        })
    )
    raise SystemExit(0)

  safe_name = _validate_single_filename(cfg["filename"])
  with tempfile.TemporaryDirectory(prefix="gemcad_ltspice_") as td:
    in_p = os.path.abspath(os.path.join(td, safe_name))
    if os.path.commonpath([in_p, os.path.abspath(td)]) != os.path.abspath(td):
      raise ValueError(f"LTspice filename escapes staging dir: {safe_name!r}")
    with open(in_p, "wb") as wf:
      wf.write(base64.b64decode(cfg["input_b64"]))
    cmd = [exe, "-b"] + (["-ascii"] if cfg.get("ascii_raw") else []) + [in_p]
    proc = subprocess.run(
        cmd,
        cwd=td,
        check=False,
        capture_output=True,
        text=True,
        timeout=float(cfg["timeout_s"]),
    )
    stem = os.path.splitext(in_p)[0]
    log_p = stem + ".log"
    log_b64 = ""
    log_truncated = False
    if os.path.isfile(log_p):
      log_size = os.path.getsize(log_p)
      with open(log_p, "rb") as lf:
        if log_size > _MAX_LOG_BYTES:
          lf.seek(log_size - _MAX_LOG_BYTES)
          log_truncated = True
        log_b64 = base64.b64encode(lf.read(_MAX_LOG_BYTES)).decode("ascii")
    raw_p = stem + ".raw"
    raw_b64 = ""
    raw_truncated = False
    if os.path.isfile(raw_p):
      if os.path.getsize(raw_p) <= _MAX_RAW_BYTES:
        with open(raw_p, "rb") as rf:
          raw_b64 = base64.b64encode(rf.read()).decode("ascii")
      else:
        raw_truncated = True
    print(
        json.dumps({
            "status": "ok",
            "solver_binary": exe,
            "returncode": proc.returncode,
            "stdout": (proc.stdout or "")[:1000],
            "stderr": (proc.stderr or "")[:1000],
            "log_b64": log_b64,
            "log_truncated": log_truncated,
            "raw_b64": raw_b64,
            "raw_truncated": raw_truncated,
        })
    )
