"""Standalone Windows GemCAD temp/sandbox sweep script.

Rendered via `script_loader.render_python_script("windows_sandbox_sweep.py",
...)`
and zlib/base64-wrapped by `sandbox_cleanup.build_windows_sweep_script`.
Strictly preserves modified or untracked user work unless
`include_modified_sandboxes=True`.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import stat
import time
from typing import Any

_MIB_BYTES = 1048576.0
_MANIFEST_FILENAME = ".gemcad_clone_manifest.json"
_WORKER_SUBDIR_RE = re.compile(r"^(?:nx|creo|allegro)_w\d+$", re.IGNORECASE)
_ENV_VAR_RE = re.compile(r"%([^%]+)%")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def _is_unc_or_device_path(raw_path: str) -> bool:
  """Returns True for UNC, mixed-slash network, or Win32/NT device paths."""
  norm = raw_path.strip().replace("/", "\\")
  low = norm.lower()
  return (
      norm.startswith("\\\\")
      or low.startswith("\\??\\")
      or low.startswith("\\device\\")
  )


def _expand_root_path(raw_path: Any) -> str:
  """Expands `%ENV_VAR%` placeholders safely, rejecting traversal/root paths."""
  s = str(raw_path or "").strip()
  if not s or _is_unc_or_device_path(s):
    return ""
  had_unc = False
  parts: list[str] = []
  pos = 0
  for match in _ENV_VAR_RE.finditer(s):
    parts.append(s[pos : match.start()])
    val = os.environ.get(match.group(1), "").strip()
    if not val or ".." in val.replace("\\", "/").split("/"):
      return ""
    vn = os.path.normpath(val.replace("\\", os.sep).replace("/", os.sep))
    if vn in (".", "..") or os.path.dirname(vn) == vn:
      return ""
    clean_v = vn.strip("\\/")
    if not clean_v or (len(clean_v) == 2 and clean_v[1] == ":"):
      return ""
    parts.append(val)
    pos = match.end()
  parts.append(s[pos:])
  expanded = "".join(parts)
  if _ENV_VAR_RE.search(expanded):
    return ""
  expanded = expanded.replace("\\", os.sep).replace("/", os.sep)
  dev_prefixes = (os.sep * 2 + "?" + os.sep, os.sep * 2 + "." + os.sep)
  if expanded.startswith(dev_prefixes) or (
      expanded.startswith(os.sep * 2) and not had_unc
  ):
    return ""
  expanded = os.path.normpath(expanded)
  if (expanded.startswith(os.sep * 2) and not had_unc) or expanded.startswith(
      dev_prefixes
  ):
    return ""
  if (
      not os.path.isabs(expanded)
      or (os.name == "nt" and not os.path.splitdrive(expanded)[0])
      or os.path.dirname(expanded) == expanded
  ):
    return ""
  return expanded


def _is_path_link_or_junction(path: str) -> bool:
  """Returns True if `path` is a symlink, NTFS junction, or reparse point."""
  if os.path.islink(path):
    return True
  isjunction_fn = getattr(os.path, "isjunction", None)
  if callable(isjunction_fn):
    try:
      if isjunction_fn(path):
        return True
    except OSError:
      return True
  try:
    st = os.lstat(path)
  except FileNotFoundError:
    return False
  except OSError:
    return True
  return _is_reparse_or_symlink(st)


def _is_unsafe_root_reparse(root_path: str) -> bool:
  """Returns True if `root_path` or its immediate `GemCAD` parent is a link."""
  if _is_path_link_or_junction(root_path):
    return True
  parent = os.path.dirname(root_path)
  return bool(
      parent
      and parent != root_path
      and os.path.basename(parent).lower() == "gemcad"
      and _is_path_link_or_junction(parent)
  )


def _norm_key(path: Any) -> str:
  raw = str(path or "").strip()
  if not raw:
    return ""
  slashed = raw.replace("\\", "/")
  normed = posixpath.normpath(slashed)
  return normed.rstrip("/").lower()


def _canonical_keys(path: Any) -> list[str]:
  """Returns normalized lexical and (when present) realpath keys."""
  raw = str(path or "").strip()
  if not raw:
    return []
  keys: list[str] = []
  lex = _norm_key(os.path.normpath(raw))
  if lex:
    keys.append(lex)
  if os.path.lexists(raw):
    try:
      real = _norm_key(os.path.realpath(raw))
    except OSError:
      real = ""
    if real and real not in keys:
      keys.append(real)
  return keys


def _is_protected(path: str, protected_keys: list[str]) -> bool:
  cand_keys = _canonical_keys(path)
  for key in cand_keys:
    for q in protected_keys:
      if key == q or key.startswith(q + "/") or q.startswith(key + "/"):
        return True
  return False


def _is_reparse_or_symlink(st: os.stat_result) -> bool:
  """Returns True for POSIX symlinks and Windows symlinks/NTFS junctions."""
  if stat.S_ISLNK(st.st_mode):
    return True
  if int(getattr(st, "st_reparse_tag", 0) or 0):
    return True
  attrs = int(getattr(st, "st_file_attributes", 0) or 0)
  return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _is_disposable_root(root_path: str, disposable_keys: set[str]) -> bool:
  key = _norm_key(root_path)
  return (
      key in disposable_keys
      or key.endswith("/cad_pool/tmp")
      or key.endswith("/gemcad_uploads")
  )


def _classify_entry(path: str, is_disposable: bool) -> tuple[str, bool, str]:
  """Returns `(classification, safe_to_auto_delete, sidecar_manifest_path)`."""
  if is_disposable:
    return "disposable_scratch", True, ""
  try:
    st = os.lstat(path)
  except OSError:
    return "user_work_or_untracked", False, ""
  is_dir = (not _is_reparse_or_symlink(st)) and stat.S_ISDIR(st.st_mode)
  manifest_path = (
      os.path.join(path, _MANIFEST_FILENAME)
      if is_dir
      else path + _MANIFEST_FILENAME
  )
  try:
    mst = os.lstat(manifest_path)
  except OSError:
    return "user_work_or_untracked", False, ""
  if _is_reparse_or_symlink(mst) or not stat.S_ISREG(mst.st_mode):
    return "user_work_or_untracked", False, ""
  sidecar = "" if is_dir else manifest_path
  try:
    with open(manifest_path, "r", encoding="utf-8") as fh:
      manifest = json.load(fh)
  except Exception:  # pylint: disable=broad-exception-caught
    return "user_work_or_untracked", False, sidecar
  if not isinstance(manifest, dict):
    return "user_work_or_untracked", False, sidecar
  try:
    schema_ver = int(manifest.get("schema_version") or 0)
  except (TypeError, ValueError):
    return "user_work_or_untracked", False, sidecar
  if schema_ver != 1:
    return "user_work_or_untracked", False, sidecar
  origin = str(manifest.get("source_origin") or "").lower()
  src_path = str(manifest.get("source_path") or "").strip()
  expected_files = manifest.get("files")
  if (
      origin not in ("windows_file", "linux_upload")
      or not isinstance(expected_files, dict)
      or not expected_files
  ):
    return "user_work_or_untracked", False, sidecar
  if origin == "windows_file" and (
      not src_path
      or _is_unc_or_device_path(src_path)
      or not os.path.exists(src_path)
  ):
    return "modified_working_copy", False, sidecar

  actual_files: dict[str, tuple[int, int]] = {}
  if is_dir:
    dir_stack = [path]
    while dir_stack:
      cur_dir = dir_stack.pop()
      try:
        with os.scandir(cur_dir) as it:
          entries = list(it)
      except OSError:
        return "modified_working_copy", False, sidecar
      for entry in entries:
        fname = entry.name
        if fname == _MANIFEST_FILENAME or fname.endswith(_MANIFEST_FILENAME):
          continue
        fpath = entry.path
        try:
          fst = os.lstat(fpath)
        except OSError:
          return "modified_working_copy", False, sidecar
        if _is_reparse_or_symlink(fst):
          return "modified_working_copy", False, sidecar
        if stat.S_ISDIR(fst.st_mode):
          dir_stack.append(fpath)
          continue
        rel = os.path.relpath(fpath, path).replace("\\", "/")
        actual_files[rel] = (int(fst.st_size), int(fst.st_mtime_ns))
  else:
    actual_files[os.path.basename(path)] = (
        int(st.st_size),
        int(st.st_mtime_ns),
    )

  if set(actual_files) != {str(k) for k in expected_files}:
    return "modified_working_copy", False, sidecar
  for rel_key, (sz, mtime_ns) in actual_files.items():
    rec = expected_files.get(rel_key)
    if not isinstance(rec, dict):
      return "modified_working_copy", False, sidecar
    try:
      exp_sz = int(rec.get("size", -1))
      exp_mt = int(rec.get("mtime_ns", -1))
    except (TypeError, ValueError):
      return "modified_working_copy", False, sidecar
    if sz != exp_sz or abs(mtime_ns - exp_mt) > 2000000:
      return "modified_working_copy", False, sidecar
  return "unmodified_clone", True, sidecar


def _measure_entry(path: str) -> tuple[int, float]:
  """Returns `(total_bytes, latest_mtime)` without following symlinks."""
  try:
    st = os.lstat(path)
  except OSError:
    return 0, 0.0
  if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
    return int(st.st_size), float(st.st_mtime)
  total_bytes = 0
  latest_mtime = float(st.st_mtime)
  stack = [path]
  while stack:
    cur = stack.pop()
    try:
      with os.scandir(cur) as it:
        for ch in it:
          try:
            cs = ch.stat(follow_symlinks=False)
          except OSError:
            continue
          if (
              ch.name != _MANIFEST_FILENAME
              and not ch.name.endswith(_MANIFEST_FILENAME)
              and cs.st_mtime > latest_mtime
          ):
            latest_mtime = float(cs.st_mtime)
          if _is_reparse_or_symlink(cs):
            total_bytes += int(cs.st_size)
          elif stat.S_ISDIR(cs.st_mode):
            stack.append(ch.path)
          else:
            total_bytes += int(cs.st_size)
    except OSError:
      pass
  return total_bytes, latest_mtime


def _unlink_reparse_or_symlink(path: str, *, is_dir: bool) -> None:
  """Unlinks a symlink or NTFS directory junction without chmod or recursion."""
  if is_dir:
    try:
      os.rmdir(path)
      return
    except OSError:
      pass
  os.unlink(path)


def _safe_unlink_file(path: str) -> None:
  """Unlinks a regular file, chmod-retrying only after verifying non-symlink."""
  try:
    os.unlink(path)
  except PermissionError:
    st = os.lstat(path)
    if _is_reparse_or_symlink(st):
      raise
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    os.unlink(path)


def _safe_rmtree(root_dir: str) -> None:
  """Deletes a directory tree without traversing symlinks or NTFS junctions."""
  root_st = os.lstat(root_dir)
  if _is_reparse_or_symlink(root_st):
    _unlink_reparse_or_symlink(root_dir, is_dir=stat.S_ISDIR(root_st.st_mode))
    return
  with os.scandir(root_dir) as it:
    entries = list(it)
  for entry in entries:
    child_path = entry.path
    try:
      child_st = os.lstat(child_path)
    except FileNotFoundError:
      continue
    if _is_reparse_or_symlink(child_st):
      _unlink_reparse_or_symlink(
          child_path, is_dir=stat.S_ISDIR(child_st.st_mode)
      )
    elif stat.S_ISDIR(child_st.st_mode):
      _safe_rmtree(child_path)
    else:
      _safe_unlink_file(child_path)
  try:
    os.rmdir(root_dir)
  except PermissionError:
    st_after = os.lstat(root_dir)
    if _is_reparse_or_symlink(st_after):
      raise
    os.chmod(root_dir, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
    os.rmdir(root_dir)


def _remove_entry(path: str, sidecar: str) -> tuple[bool, bool]:
  """Removes file or directory tree; returns `(deleted_ok, was_locked)`."""
  try:
    st = os.lstat(path)
  except FileNotFoundError:
    if sidecar:
      try:
        os.unlink(sidecar)
      except OSError:
        pass
    return True, False
  except OSError:
    return False, True
  try:
    if _is_reparse_or_symlink(st):
      _unlink_reparse_or_symlink(path, is_dir=stat.S_ISDIR(st.st_mode))
    elif not stat.S_ISDIR(st.st_mode):
      _safe_unlink_file(path)
    else:
      _safe_rmtree(path)
    if sidecar:
      try:
        os.unlink(sidecar)
      except OSError:
        pass
    return True, False
  except FileNotFoundError:
    return True, False
  except OSError:
    return False, True


def main(cfg: dict[str, Any]) -> None:
  """Sweeps eligible Windows GemCAD sandbox/temp entries and prints JSON."""
  marker = str(cfg.get("marker") or "")
  protected_keys: list[str] = []
  for p in cfg["protected"]:
    for key in _canonical_keys(p):
      if key not in protected_keys:
        protected_keys.append(key)
  disposable_keys = {
      k for k in (_norm_key(_expand_root_path(p)) for p in cfg["disp"]) if k
  }

  now = time.time()
  max_age_s = (
      float(cfg["max_age_hours"]) * 3600.0
      if float(cfg["max_age_hours"]) >= 0
      else -1.0
  )
  max_bytes = (
      int(float(cfg["max_total_mb"]) * _MIB_BYTES)
      if float(cfg["max_total_mb"]) >= 0
      else -1
  )
  warn_bytes = max(0, int(float(cfg["warn_mb"]) * _MIB_BYTES))
  grace_s = float(cfg["grace_s"])
  dry_run = bool(cfg["dry_run"])
  inc_mod = bool(cfg["inc_mod"])

  roots_scanned: list[str] = []
  per_root_acc: dict[str, dict[str, Any]] = {}
  items: list[dict[str, Any]] = []
  seen_roots: set[str] = set()

  for raw_rt in cfg["roots"]:
    rt = _expand_root_path(raw_rt)
    if not rt or _is_unsafe_root_reparse(rt) or not os.path.isdir(rt):
      continue
    real_rt = os.path.realpath(rt)
    root_key = os.path.normcase(real_rt)
    if root_key in seen_roots:
      continue
    seen_roots.add(root_key)
    is_disp = _is_disposable_root(rt, disposable_keys)
    roots_scanned.append(rt)
    per_root_acc[rt] = {
        "tier": "disposable_scratch" if is_disp else "sandbox_clones",
        "before_bytes": 0,
        "reclaimed_bytes": 0,
        "deleted_count": 0,
        "remaining_items": 0,
        "preserved_user_work_count": 0,
    }
    try:
      entries = list(os.scandir(rt))
    except OSError:
      continue
    candidates: list[str] = []
    for entry in entries:
      if entry.name == _MANIFEST_FILENAME or entry.name.endswith(
          _MANIFEST_FILENAME
      ):
        continue
      try:
        entry_st = entry.stat(follow_symlinks=False)
        is_link = _is_reparse_or_symlink(entry_st)
        is_dir = (not is_link) and stat.S_ISDIR(entry_st.st_mode)
      except OSError:
        continue
      if is_dir and (not is_disp) and _WORKER_SUBDIR_RE.match(entry.name):
        try:
          with os.scandir(entry.path) as sub_it:
            for sub in sub_it:
              if sub.name != _MANIFEST_FILENAME and not sub.name.endswith(
                  _MANIFEST_FILENAME
              ):
                candidates.append(sub.path)
        except OSError:
          continue
      else:
        candidates.append(entry.path)

    for cand_path in candidates:
      try:
        cand_st = os.lstat(cand_path)
      except OSError:
        continue
      real_cand = os.path.realpath(cand_path)
      if not _is_reparse_or_symlink(cand_st):
        try:
          common = os.path.commonpath([real_cand, real_rt])
        except ValueError:
          continue
        if common != real_rt or real_cand == real_rt:
          continue
      size_bytes, mtime = _measure_entry(cand_path)
      age_s = max(0.0, now - mtime) if mtime > 0 else 0.0
      protected = (
          (grace_s > 0 and age_s < grace_s)
          or _is_protected(cand_path, protected_keys)
          or _is_protected(real_cand, protected_keys)
      )
      classification, safe_auto, sidecar = _classify_entry(cand_path, is_disp)
      eligible = (not protected) and (safe_auto or inc_mod)
      per_root_acc[rt]["before_bytes"] += size_bytes
      items.append({
          "root": rt,
          "path": cand_path,
          "size_bytes": size_bytes,
          "mtime": mtime,
          "age_s": age_s,
          "protected": protected,
          "classification": classification,
          "safe_auto": safe_auto,
          "sidecar": sidecar,
          "eligible": eligible,
          "deleted": False,
          "locked": False,
      })

  before_bytes = sum(int(x["size_bytes"]) for x in items)
  stats = {
      "reclaimed_bytes": 0,
      "deleted_by_age": 0,
      "deleted_by_size": 0,
      "locked_skipped": 0,
  }
  deleted_items: list[str] = []

  def _try_delete(item: dict[str, Any], reason: str) -> bool:
    if not dry_run:
      ok, locked = _remove_entry(item["path"], item["sidecar"])
      if not ok:
        if locked:
          item["locked"] = True
          stats["locked_skipped"] += 1
        return False
    item["deleted"] = True
    stats["reclaimed_bytes"] += item["size_bytes"]
    per_root_acc[item["root"]]["reclaimed_bytes"] += item["size_bytes"]
    per_root_acc[item["root"]]["deleted_count"] += 1
    if reason == "age":
      stats["deleted_by_age"] += 1
    else:
      stats["deleted_by_size"] += 1
    if len(deleted_items) < 50:
      deleted_items.append(item["path"])
    return True

  if max_age_s >= 0:
    for item in items:
      if item["eligible"] and item["age_s"] >= max_age_s:
        _try_delete(item, "age")

  remaining_bytes = max(0, before_bytes - stats["reclaimed_bytes"])
  if max_bytes >= 0 and remaining_bytes > max_bytes:
    survivors = [
        x
        for x in items
        if not x["deleted"] and x["eligible"] and not x["locked"]
    ]
    survivors.sort(key=lambda x: x["mtime"])
    for item in survivors:
      if remaining_bytes <= max_bytes:
        break
      if _try_delete(item, "size"):
        remaining_bytes = max(0, remaining_bytes - item["size_bytes"])

  preserved_items = [
      x for x in items if not x["deleted"] and not x["safe_auto"]
  ]
  preserved_bytes = sum(int(x["size_bytes"]) for x in preserved_items)
  for item in items:
    if not item["deleted"]:
      per_root_acc[item["root"]]["remaining_items"] += 1
      if not item["safe_auto"]:
        per_root_acc[item["root"]]["preserved_user_work_count"] += 1

  per_root_out = {
      rt: {
          "tier": v["tier"],
          "before_mb": round(v["before_bytes"] / _MIB_BYTES, 2),
          "after_mb": round(
              max(0, v["before_bytes"] - v["reclaimed_bytes"]) / _MIB_BYTES, 2
          ),
          "reclaimed_mb": round(v["reclaimed_bytes"] / _MIB_BYTES, 2),
          "deleted_count": v["deleted_count"],
          "remaining_items": v["remaining_items"],
          "preserved_user_work_count": v["preserved_user_work_count"],
      }
      for rt, v in per_root_acc.items()
  }
  if dry_run:
    entries_preview = [
        {
            "path": x["path"],
            "size_mb": round(x["size_bytes"] / _MIB_BYTES, 2),
            "age_hours": round(x["age_s"] / 3600.0, 1),
            "classification": x["classification"],
            "safe_to_auto_delete": x["safe_auto"],
            "would_delete": x["deleted"],
        }
        for x in sorted(items, key=lambda y: y["size_bytes"], reverse=True)[:50]
    ]
  else:
    entries_preview = []
  after_bytes = max(0, before_bytes - stats["reclaimed_bytes"])
  after_mb = round(after_bytes / _MIB_BYTES, 2)
  preserved_mb = round(preserved_bytes / _MIB_BYTES, 2)
  if warn_bytes > 0 and after_bytes >= warn_bytes:
    warn_msg = (
        f"Windows GemCAD temp/sandbox folders are using {after_mb:.0f} MB "
        f"({len(preserved_items)} modified or untracked items, "
        f"{preserved_mb:.0f} MB, were preserved so no user work is lost). "
        "Run gemcad_session(action='cleanup_sandboxes', dry_run=True) to "
        "review and clean up."
    )
  else:
    warn_msg = ""
  out = {
      "status": "ok",
      "dry_run": dry_run,
      "include_modified_sandboxes": inc_mod,
      "roots_scanned": roots_scanned,
      "items_scanned": len(items),
      "before_bytes": before_bytes,
      "before_mb": round(before_bytes / _MIB_BYTES, 2),
      "after_bytes": after_bytes,
      "after_mb": after_mb,
      "reclaimed_bytes": stats["reclaimed_bytes"],
      "reclaimed_mb": round(stats["reclaimed_bytes"] / _MIB_BYTES, 2),
      "deleted_count": stats["deleted_by_age"] + stats["deleted_by_size"],
      "deleted_by_age_count": stats["deleted_by_age"],
      "deleted_by_size_count": stats["deleted_by_size"],
      "protected_skipped_count": sum(1 for x in items if x["protected"]),
      "locked_skipped_count": stats["locked_skipped"],
      "preserved_user_work_count": len(preserved_items),
      "preserved_user_work_bytes": preserved_bytes,
      "preserved_user_work_mb": preserved_mb,
      "disk_usage_warning": warn_msg,
      "deleted_items": deleted_items,
      "entries_preview": entries_preview,
      "per_root": per_root_out,
      "policy": {
          "max_age_hours": cfg["max_age_hours"],
          "max_total_mb": cfg["max_total_mb"],
          "warn_threshold_mb": cfg["warn_mb"],
          "min_grace_seconds": grace_s,
          "include_modified_sandboxes": inc_mod,
      },
  }
  print(marker + json.dumps(out))
