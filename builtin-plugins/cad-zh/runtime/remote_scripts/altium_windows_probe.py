"""Windows Altium Designer + LTspice + live dispatcher probe script.

Rendered by `altium_adapter.py` with `win32_process_enum.py` prepended.
"""

# pylint: disable=broad-exception-caught

import glob
import json
import os
import tempfile
import time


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


def _find_altium():
  """Discovers installed Altium Designer `X2.EXE` binaries."""
  cands = []
  for root in (
      _safe_abs_env_root("ProgramFiles", r"C:\Program Files"),
      _safe_abs_env_root("ProgramFiles(x86)", r"C:\Program Files (x86)"),
  ):
    if not root:
      continue
    for hit in sorted(
        glob.glob(os.path.join(root, "Altium", "*", "X2.EXE")), reverse=True
    ):
      if os.path.isfile(hit):
        cands.append(hit)
    direct = os.path.join(root, "Altium", "X2.EXE")
    if os.path.isfile(direct):
      cands.append(direct)
  return cands


def _find_ltspice():
  """Discovers installed LTspice executables."""
  local_app = _safe_abs_env_root("LOCALAPPDATA")
  prog = _safe_abs_env_root("ProgramFiles", r"C:\Program Files")
  cands = []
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
  return [c for c in cands if c and os.path.isfile(c)]


def _find_license_files():
  """Discovers local Altium `.alf` license files."""
  hits = []
  for pat in (
      r"C:\ProgramData\Altium\*.alf",
      r"C:\ProgramData\Altium\*\*.alf",
      r"C:\Program Files\Altium\*\*.alf",
  ):
    hits.extend(glob.glob(pat))
  return sorted(set(hits))[:20]


def _probe_live_dispatcher(default_ipc_dir=r"C:\cad_pool\gemcad_altium_ipc"):
  """Inspects live Altium Dispatcher IPC directory and heartbeat freshness."""
  env_ipc = _safe_abs_env_root("GEMCAD_ALTIUM_IPC_DIR")
  if env_ipc:
    ipc_dir = env_ipc
  else:
    ipc_dir = default_ipc_dir
    local_app = _safe_abs_env_root("LOCALAPPDATA")
    user_prof = _safe_abs_env_root("USERPROFILE")
    if local_app:
      fallback_ipc = os.path.join(local_app, "GemCAD", "altium_ipc")
    elif user_prof:
      fallback_ipc = os.path.join(
          user_prof, "AppData", "Local", "GemCAD", "altium_ipc"
      )
    else:
      fallback_ipc = os.path.join(tempfile.gettempdir(), "GemCAD", "altium_ipc")
    has_default = os.path.isfile(
        os.path.join(ipc_dir, "heartbeat.json")
    ) or os.path.isfile(os.path.join(ipc_dir, "gemcad_altium_dispatcher.pas"))
    if fallback_ipc and not has_default:
      has_fallback = os.path.isfile(
          os.path.join(fallback_ipc, "heartbeat.json")
      ) or os.path.isfile(
          os.path.join(fallback_ipc, "gemcad_altium_dispatcher.pas")
      )
      if has_fallback:
        ipc_dir = fallback_ipc
      else:
        if os.path.exists(ipc_dir):
          probe_dir = ipc_dir if os.path.isdir(ipc_dir) else ""
        else:
          pool_dir = os.path.dirname(ipc_dir.rstrip("\\/"))
          pool_norm = pool_dir.rstrip("\\/")
          is_root = (
              not pool_norm
              or os.path.dirname(pool_dir) == pool_dir
              or (len(pool_norm) == 2 and pool_norm[1] == ":")
          )
          probe_dir = (
              pool_dir if (not is_root and os.path.isdir(pool_dir)) else ""
          )
        default_writable = False
        if probe_dir:
          try:
            with tempfile.NamedTemporaryFile(
                dir=probe_dir, prefix=".gemcad_write_probe_", delete=True
            ):
              default_writable = True
          except OSError:
            default_writable = False
        if not default_writable:
          ipc_dir = fallback_ipc

  hb_path = os.path.join(ipc_dir, "heartbeat.json")
  info = {
      "ipc_dir": ipc_dir,
      "dispatcher_installed": os.path.isfile(
          os.path.join(ipc_dir, "gemcad_altium_dispatcher.pas")
      ),
      "dispatcher_alive": False,
      "heartbeat": {},
      "byo_eda_agent_detected": False,
      "byo_eda_agent_ipc_dir": "",
  }
  if os.path.isfile(hb_path):
    try:
      age_s = max(0.0, time.time() - os.path.getmtime(hb_path))
      with open(hb_path, "r", encoding="utf-8", errors="replace") as fh:
        hb = json.loads(fh.read())
      info["heartbeat"] = hb
      info["heartbeat_age_s"] = round(age_s, 2)
      info["dispatcher_alive"] = age_s <= 30.0
    except Exception:
      pass
  byo_cands = []
  eda_env = _safe_abs_env_root("EDA_AGENT_IPC_DIR")
  if eda_env:
    byo_cands.append(eda_env)
  temp_root = _safe_abs_env_root("TEMP")
  if temp_root:
    byo_cands.append(os.path.join(temp_root, "altium_mcp"))
  user_prof = _safe_abs_env_root("USERPROFILE")
  if user_prof:
    byo_cands.append(os.path.join(user_prof, ".eda_agent"))
  for cand in byo_cands:
    if os.path.isdir(cand):
      info["byo_eda_agent_detected"] = True
      info["byo_eda_agent_ipc_dir"] = cand
      break
  return info


def main() -> None:
  """Emits JSON summary of installed Altium/LTspice tools and live processes."""
  find_procs = globals()["_find_active_processes"]
  altium_exes = _find_altium()
  ltspice_exes = _find_ltspice()
  print(
      json.dumps({
          "altium_installed": bool(altium_exes),
          "altium_executables": altium_exes,
          "altium_primary_exe": altium_exes[0] if altium_exes else "",
          "ltspice_installed": bool(ltspice_exes),
          "ltspice_executables": ltspice_exes,
          "ltspice_primary_exe": ltspice_exes[0] if ltspice_exes else "",
          "license_env": {
              "ALTIUM_LICENSE_SERVER": os.environ.get(
                  "ALTIUM_LICENSE_SERVER", ""
              ),
              "AD_LICENSE_SERVER": os.environ.get("AD_LICENSE_SERVER", ""),
          },
          "license_files": _find_license_files(),
          "active_processes": find_procs(),
          "live_dispatcher": _probe_live_dispatcher(),
      })
  )
