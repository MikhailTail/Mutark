"""SolidWorks PDM vault discovery, lock inspection, and safe check-out script."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel

from __future__ import annotations

import os
import stat
import subprocess
from typing import Any


def _norm_win(val: Any) -> str:
  s = str(val or "").strip().replace("/", "\\")
  while len(s) > 3 and s.endswith("\\"):
    s = s[:-1]
  return s.lower()


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Inspects Windows storage tier, PDM vault registry, and file lock state."""
  discovered_vaults: list[dict[str, str]] = []
  seen_vault_keys: set[tuple[str, str]] = set()

  def _add_vault(vname: str, vroot: str, source: str, server: str = "") -> None:
    clean_root = str(vroot or "").strip().strip('"')
    clean_name = str(vname or "").strip()
    if not clean_name and clean_root:
      clean_name = os.path.basename(clean_root.rstrip("\\/"))
    key = (clean_name.lower(), _norm_win(clean_root))
    if not clean_name and not clean_root:
      return
    if key in seen_vault_keys:
      return
    seen_vault_keys.add(key)
    entry = {
        "vault_name": clean_name,
        "root_path": clean_root,
        "source": source,
    }
    if server:
      entry["server"] = str(server)
    discovered_vaults.append(entry)

  try:
    import winreg

    reg_keys = (
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\SolidWorks\Applications\PDMWorks Enterprise\Vaults",
            "hkcu_vaults",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\SolidWorks\Applications\PDMWorks Enterprise\Vaults",
            "hklm_vaults",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            (
                r"SOFTWARE\WOW6432Node\SolidWorks\Applications\PDMWorks"
                r" Enterprise\Vaults"
            ),
            "hklm_wow64_vaults",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\SolidWorks\Applications\PDMWorks Enterprise\Databases",
            "hklm_databases",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            (
                r"SOFTWARE\WOW6432Node\SolidWorks\Applications\PDMWorks"
                r" Enterprise\Databases"
            ),
            "hklm_wow64_databases",
        ),
        (
            winreg.HKEY_CURRENT_USER,
            r"Software\Conisio\Vaults",
            "hkcu_conisio",
        ),
        (
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Conisio\Vaults",
            "hklm_conisio",
        ),
    )
    db_names_without_root: list[tuple[str, str, str]] = []
    for hive, sub, src in reg_keys:
      try:
        with winreg.OpenKey(hive, sub) as rk:
          nsub = winreg.QueryInfoKey(rk)[0]
          for idx in range(nsub):
            try:
              sub_name = str(winreg.EnumKey(rk, idx))
              with winreg.OpenKey(rk, sub_name) as vk:
                vroot = ""
                vserver = ""
                vdb = sub_name
                for cand_val in (
                    "Path",
                    "RootPath",
                    "ViewPath",
                    "LocalPath",
                    "VaultRoot",
                    "",
                ):
                  try:
                    val_raw, _ = winreg.QueryValueEx(vk, cand_val)
                    s_val = str(val_raw or "").strip().strip('"')
                    if len(s_val) >= 3 and s_val[1] == ":":
                      vroot = s_val
                      break
                  except OSError:
                    continue
                try:
                  sv, _ = winreg.QueryValueEx(vk, "ServerLoc")
                  vserver = str(sv or "").strip()
                except OSError:
                  pass
                try:
                  dn, _ = winreg.QueryValueEx(vk, "DbName")
                  if str(dn or "").strip():
                    vdb = str(dn).strip()
                except OSError:
                  pass
                if vroot:
                  _add_vault(vdb, vroot, src, vserver)
                else:
                  db_names_without_root.append((vdb, src, vserver))
            except OSError:
              continue
      except OSError:
        continue

    known_names = {
        v["vault_name"].lower() for v in discovered_vaults if v.get("root_path")
    }
    for vdb, src, vserver in db_names_without_root:
      if vdb.lower() in known_names:
        continue
      found_root = ""
      for cand_dir in (
          os.path.join("C:\\", vdb),
          os.path.join("C:\\", "SWPDM", vdb),
      ):
        if os.path.isdir(cand_dir):
          found_root = cand_dir
          break
      _add_vault(vdb, found_root, src, vserver)
  except Exception:
    pass

  swpdm_base = os.path.join("C:\\", "SWPDM")
  if os.path.isdir(swpdm_base):
    try:
      for entry_d in sorted(os.listdir(swpdm_base)):
        dp = os.path.join(swpdm_base, entry_d)
        if os.path.isdir(dp):
          _add_vault(entry_d, dp, "swpdm_dir")
    except OSError:
      pass

  p = str(cfg["raw_windows_path"] or "")
  if not p:
    with_root = [
        v["root_path"] for v in discovered_vaults if v.get("root_path")
    ]
    p = with_root[0] if with_root else swpdm_base
  act = str(cfg["action"] or "inspect")
  norm_p = _norm_win(os.path.abspath(p)) if p else ""

  tier = "local_windows_folder"
  vault_name = ""
  vault_root = ""
  pdm_source = "default"

  best_len = -1
  for v in discovered_vaults:
    vr = str(v.get("root_path") or "")
    vn = str(v.get("vault_name") or "")
    nr = _norm_win(vr)
    if nr and (norm_p == nr or norm_p.startswith(nr + "\\")):
      if len(nr) > best_len:
        best_len = len(nr)
        tier = "solidworks_pdm_vault"
        vault_name = vn or os.path.basename(vr.rstrip("\\/"))
        vault_root = vr
        pdm_source = "windows_registry"

  if tier != "solidworks_pdm_vault":
    parts = norm_p.split("\\")
    if "\\swpdm\\" in norm_p or norm_p.startswith("c:\\swpdm"):
      tier = "solidworks_pdm_vault"
      pdm_source = "swpdm_path_convention"
      for idx, seg in enumerate(parts):
        if seg == "swpdm" and idx + 1 < len(parts):
          vault_name = parts[idx + 1]
          vault_root = os.path.join(swpdm_base, vault_name)
          break
    elif norm_p.startswith("g:\\"):
      tier = "google_drive_desktop"
      pdm_source = "drive_letter"

  exists = os.path.exists(p)
  is_dir = os.path.isdir(p)
  ro = False
  size_b = 0
  has_lock = False
  if exists and not is_dir:
    st = os.stat(p)
    size_b = st.st_size
    ro = not bool(st.st_mode & stat.S_IWRITE)
    lock_path = os.path.join(os.path.dirname(p), "~$" + os.path.basename(p))
    has_lock = os.path.exists(lock_path)

  vpn_tunnel_swpdm = False
  ice_exe = str(cfg.get("vpn_client_exe") or "")
  if ice_exe and os.path.exists(ice_exe):
    try:
      ir = subprocess.run(
          [ice_exe, "status"],
          capture_output=True,
          text=True,
          timeout=4,
          check=False,
      )
      txt = (ir.stdout or "") + (ir.stderr or "")
      vpn_tunnel_swpdm = "swpdm" in txt and "CONNECTED" in txt
    except Exception:
      pass

  pdm_com: dict[str, Any] = {"edm_client_installed": False}
  try:
    import win32com.client

    vault = win32com.client.Dispatch("ConisioLib.EdmVault")
    pdm_com["edm_client_installed"] = True
    if not vault_name and p:
      try:
        com_vn = str(vault.GetVaultNameFromPath(p) or "").strip()
        if com_vn:
          vault_name = com_vn
          tier = "solidworks_pdm_vault"
          pdm_source = "edm_com_get_vault_name_from_path"
      except Exception:
        pass
    if vault_name:
      try:
        vault.LoginAuto(vault_name, 0)
        pdm_com["logged_in"] = bool(vault.IsLoggedIn)
        if vault.IsLoggedIn:
          try:
            rf = str(getattr(vault, "RootFolderPath", "") or "").strip()
            if rf and not vault_root:
              vault_root = rf
              _add_vault(vault_name, rf, "edm_com_root")
          except Exception:
            pass
        if vault.IsLoggedIn and exists and not is_dir:
          pdm_folder = None
          pdm_file = None
          parent_dir = os.path.dirname(p)
          if parent_dir:
            pdm_folder = vault.GetFolderFromPath(parent_dir)
          if pdm_folder is not None:
            pdm_file = pdm_folder.GetFile(os.path.basename(p))
          else:
            pdm_com["vault_note"] = (
                f"PDM folder not found in vault for directory: {parent_dir}"
            )
          if pdm_file is not None:
            pdm_com["is_locked_checked_out"] = bool(pdm_file.IsLocked)
            locked_by = str(getattr(pdm_file, "LockedByUserName", "") or "")
            pdm_com["locked_by"] = locked_by
            pdm_com["locked_by_user"] = locked_by
            try:
              pdm_com["workflow_state"] = str(pdm_file.CurrentState.Name)
            except Exception:
              pass
            if (
                act == "checkout"
                and not pdm_file.IsLocked
                and pdm_folder is not None
            ):
              pdm_file.LockFile(pdm_folder.ID, 0)
              pdm_com["checkout_performed"] = True
              st2 = os.stat(p)
              ro = not bool(st2.st_mode & stat.S_IWRITE)
      except Exception as ve:
        pdm_com["vault_note"] = str(ve)
  except Exception:
    pass

  if act == "checkout" and ro and not pdm_com.get("checkout_performed"):
    disp_root = vault_root or os.path.dirname(p) or swpdm_base
    vpn_hint = str(cfg.get("vpn_connect_hint") or "")
    pdm_com["checkout_performed"] = False
    pdm_com["checkout_guidance"] = (
        "GemCAD never strips FILE_ATTRIBUTE_READONLY behind SolidWorks PDM's"
        " back. To edit the vault original in-place, right-click the file in"
        f" Windows Explorer ({disp_root}) -> SOLIDWORKS PDM -> Check Out"
        f"{vpn_hint}, OR use sw_attach_or_open_project(mode='working_copy') to"
        " iterate immediately on a writable sandbox branch."
    )

  rec_mode = "working_copy"
  if not ro and not has_lock and tier == "local_windows_folder":
    rec_mode = "working_copy_or_in_place"

  host_globals["result"] = {
      "windows_path": p,
      "exists": exists,
      "is_directory": is_dir,
      "size_bytes": size_b,
      "storage_tier": tier,
      "pdm_vault_name": vault_name,
      "pdm_vault_root": vault_root,
      "pdm_detection_source": pdm_source,
      "discovered_pdm_vaults": discovered_vaults,
      "read_only_checked_in": ro,
      "writable": exists and not is_dir and not ro,
      "has_sw_lock_file": has_lock,
      "vpn_tunnel_swpdm_connected": vpn_tunnel_swpdm,
      "pdm_vault_info": pdm_com,
      "recommended_gemcad_mode": rec_mode,
  }
