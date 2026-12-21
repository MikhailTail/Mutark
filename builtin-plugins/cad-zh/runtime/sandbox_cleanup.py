r"""Zero-data-loss cross-adapter Windows sandbox disk cleanup for GemCAD.

All Windows desktop CAD/ECAD adapters (Siemens NX, PTC Creo, Cadence Allegro,
Altium Designer, SOLIDWORKS) stage temporary clones and scratch logs on the
engineer's Windows machine across two distinct tiers:

  1. Guaranteed-disposable scratch (`DEFAULT_DISPOSABLE_SCRATCH_ROOTS`):
     - `C:\cad_pool\tmp` (NX syslogs and scratch logs)
     - `C:\sw_pool\gemcad_uploads` (staged mirrors of files that still live on
       Linux)
     Always safe to auto-reclaim by age TTL (default 48h) and LRU size cap
     (default 3 GiB).

  2. Working-copy sandbox roots (`DEFAULT_SANDBOX_CLONE_ROOTS`):
     - `C:\cad_pool\gemcad_sandboxes` (`nx_w*`, `creo_w*`, `allegro_w*`,
       `altium_*`)
     - `C:\sw_pool\gemcad_sandboxes` (SOLIDWORKS Pack & Go working copies)
     - `%LOCALAPPDATA%\GemCAD\sandboxes`,
       `%USERPROFILE%\AppData\Local\GemCAD\sandboxes`, and
       `%TEMP%\GemCAD\sandboxes` (per-user fallbacks on non-admin installs
       without `C:\cad_pool`)
     Because engineers may iterate on `working_copy` edits over multiple days
     before exporting back to PDM/Teamcenter/Drive, automatic background sweeps
     NEVER delete an entry in a sandbox clone root unless a provenance manifest
     (`.gemcad_clone_manifest.json` or `<file>.gemcad_clone_manifest.json`)
     proves:
       (a) if `source_origin == "windows_file"`, `source_path` still exists on
           disk, AND
       (b) every file in the sandbox matches its cloned size and mtime with no
           new untracked files added (`unmodified_clone`).

     Modified working copies (`modified_working_copy`) and legacy/untracked
     sandboxes (`user_work_or_untracked`) are NEVER auto-deleted. Instead, when
     sandbox storage exceeds `DEFAULT_SANDBOX_WARN_THRESHOLD_MB` (default 2
     GiB),
     a non-blocking `disk_usage_warning` is surfaced in `gemcad_status` so the
     engineer can review items via `gemcad_session(action="cleanup_sandboxes")`
     (which defaults to `dry_run=True` and `include_modified_sandboxes=False`).
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Mapping, Sequence
import contextlib
import io
import json
import os
import re
import shutil
import stat
import sys
import threading
import time
import tokenize
from typing import Any
import zlib

import script_loader
import windows_bootstrap

CLONE_MANIFEST_FILENAME = ".gemcad_clone_manifest.json"
CLONE_MANIFEST_SUFFIX = ".gemcad_clone_manifest.json"

DEFAULT_DISPOSABLE_SCRATCH_ROOTS: tuple[str, ...] = (
    r"C:\cad_pool\tmp",
    r"C:\sw_pool\gemcad_uploads",
)
# Per-user fallbacks that adapters use when `C:\cad_pool` is not writable
# (non-admin installs; see `altium_adapter._localappdata_gemcad_subdir`).
# `%VAR%` references are expanded on the Windows host that runs the sweep.
PER_USER_SANDBOX_CLONE_ROOTS: tuple[str, ...] = (
    r"%LOCALAPPDATA%\GemCAD\sandboxes",
    r"%USERPROFILE%\AppData\Local\GemCAD\sandboxes",
    r"%TEMP%\GemCAD\sandboxes",
)
DEFAULT_SANDBOX_CLONE_ROOTS: tuple[str, ...] = (
    r"C:\cad_pool\gemcad_sandboxes",
    r"C:\sw_pool\gemcad_sandboxes",
    *PER_USER_SANDBOX_CLONE_ROOTS,
)
DEFAULT_WINDOWS_SANDBOX_ROOTS: tuple[str, ...] = (
    DEFAULT_SANDBOX_CLONE_ROOTS + DEFAULT_DISPOSABLE_SCRATCH_ROOTS
)

DEFAULT_SANDBOX_MAX_AGE_HOURS = 48.0
DEFAULT_SANDBOX_MAX_TOTAL_MB = 3072.0
DEFAULT_SANDBOX_WARN_THRESHOLD_MB = 2048.0
DEFAULT_AUTO_SWEEP_INTERVAL_S = 1800.0
DEFAULT_ACTIVE_GRACE_SECONDS = 300.0
DEFAULT_SWEEP_TIMEOUT_S = 20.0
_MTIME_NS_TOLERANCE = 2_000_000  # 2 ms tolerance for NTFS/FAT rounding.
_MAX_REPORTED_DELETED_ITEMS = 50
_MAX_PREVIEW_ITEMS = 50
_SWEEP_JSON_MARKER = "GEMCAD_SANDBOX_SWEEP_JSON:"
_BYTES_PER_MB = 1024.0 * 1024.0

_WORKER_CONTAINER_RE = re.compile(r"^(?:nx|creo|allegro)_w\d+$", re.IGNORECASE)
_ENV_VAR_RE = re.compile(r"%([^%]+)%")
_SUPPORTED_TRANSPORTS = frozenset({
    "local_windows",
    "uplink_v2",
    "ssh_control_master",
})

_SWEEP_STATE_LOCK = threading.Lock()
_LAST_AUTO_SWEEP_MONOTONIC = 0.0
_AUTO_SWEEP_IN_FLIGHT = False
_LAST_SWEEP_SUMMARY: dict[str, Any] | None = None


def _env_float(name: str, default: float, *, minimum: float = 0.0) -> float:
  """Parses a non-negative float environment override safely."""
  raw = os.environ.get(name, "").strip()
  if not raw:
    return default
  try:
    val = float(raw)
  except ValueError:
    return default
  return max(minimum, val)


def _auto_sweep_enabled() -> bool:
  """Returns True unless automatic background sweeping is explicitly disabled."""
  raw = os.environ.get("GEMCAD_SANDBOX_AUTO_SWEEP", "1").strip().lower()
  return raw not in ("0", "false", "no", "off")


def _norm_path_key(raw_path: str) -> str:
  """Normalizes a POSIX or Windows path for case-insensitive containment checks."""
  cleaned = str(raw_path or "").strip().replace("\\", "/")
  while len(cleaned) > 1 and cleaned.endswith("/"):
    cleaned = cleaned[:-1]
  return cleaned.lower()


def _expand_root(raw_root: str) -> str:
  r"""Expands `%VAR%` references in a root and normalizes it for this host.

  Args:
    raw_root: Root such as `%LOCALAPPDATA%\GemCAD\sandboxes`.

  Returns:
    The normalized root, or `""` when it is empty, contains an unset/empty/
    traversal/root-only `%VAR%`, synthesizes a UNC or Win32 device path, is
    relative (including Windows drive-relative `\foo`), or resolves to a
    filesystem/drive root.
  """
  stripped = str(raw_root or "").strip()
  if not stripped:
    return ""
  had_unc = stripped.startswith(("\\\\", "//"))
  parts: list[str] = []
  pos = 0
  for match in _ENV_VAR_RE.finditer(stripped):
    parts.append(stripped[pos : match.start()])
    val = os.environ.get(match.group(1), "").strip()
    if not val:
      return ""
    if ".." in val.replace("\\", "/").split("/"):
      return ""
    val_norm = os.path.normpath(val.replace("\\", os.sep).replace("/", os.sep))
    if val_norm in (".", "..") or os.path.dirname(val_norm) == val_norm:
      return ""
    core = val_norm.strip("\\/")
    if not core or (len(core) == 2 and core[1] == ":"):
      return ""
    parts.append(val)
    pos = match.end()
  parts.append(stripped[pos:])
  expanded = "".join(parts)
  if _ENV_VAR_RE.search(expanded):
    return ""
  converted = expanded.replace("\\", os.sep).replace("/", os.sep)
  device_prefixes = (f"{os.sep * 2}?{os.sep}", f"{os.sep * 2}.{os.sep}")
  if converted.startswith(device_prefixes):
    return ""
  if converted.startswith(os.sep * 2) and not had_unc:
    return ""
  norm = os.path.normpath(converted)
  if norm.startswith(os.sep * 2) and not had_unc:
    return ""
  if norm.startswith(device_prefixes):
    return ""
  if not os.path.isabs(norm):
    return ""
  if os.name == "nt" and not os.path.splitdrive(norm)[0]:
    return ""
  if os.path.dirname(norm) == norm:
    return ""
  return norm


def _is_symlink_or_junction(path: str) -> bool:
  """Returns True if `path` is a symlink or Windows NTFS junction/reparse."""
  if os.path.islink(path):
    return True
  isjunction = getattr(os.path, "isjunction", None)
  if callable(isjunction):
    try:
      if isjunction(path):
        return True
    except OSError:
      return True
  try:
    st = os.lstat(path)
  except FileNotFoundError:
    return False
  except OSError:
    return True
  if getattr(st, "st_reparse_tag", 0):
    return True
  reparse_attr = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
  return bool(getattr(st, "st_file_attributes", 0) & reparse_attr)


def _has_untrusted_root_reparse(root: str) -> bool:
  """Returns True if `root` or its `GemCAD` parent is a symlink or junction."""
  if _is_symlink_or_junction(root):
    return True
  parent = os.path.dirname(root)
  if (
      parent
      and parent != root
      and os.path.basename(parent).lower() == "gemcad"
      and _is_symlink_or_junction(parent)
  ):
    return True
  return False


def _is_within_root(candidate_real: str, root_real: str) -> bool:
  """Returns True if `candidate_real` is strictly inside `root_real`."""
  try:
    common = os.path.commonpath([candidate_real, root_real])
  except ValueError:
    return False
  return common == root_real and candidate_real != root_real


def _is_path_protected(item_path: str, protected_keys: Sequence[str]) -> bool:
  """Returns True if `item_path` overlaps any protected active path."""
  if not protected_keys:
    return False
  item_key = _norm_path_key(item_path)
  if not item_key:
    return False
  for prot in protected_keys:
    if (
        item_key == prot
        or item_key.startswith(prot + "/")
        or prot.startswith(item_key + "/")
    ):
      return True
  return False


def _is_disposable_root(root: str, disposable_keys: frozenset[str]) -> bool:
  """Returns True if `root` is classified as guaranteed-disposable scratch."""
  key = _norm_path_key(root)
  if key in disposable_keys:
    return True
  return key.endswith("/cad_pool/tmp") or key.endswith("/gemcad_uploads")


def _classify_sandbox_entry(
    entry_path: str, *, is_disposable: bool
) -> tuple[str, bool, str]:
  r"""Classifies an entry for zero-data-loss eligibility.

  Args:
    entry_path: Candidate file or directory path.
    is_disposable: True when `entry_path` sits inside a guaranteed-disposable
      scratch root (`C:\\cad_pool\\tmp` or `C:\\sw_pool\\gemcad_uploads`).

  Returns:
    `(classification, safe_to_auto_delete, sidecar_manifest_path)`:
    `classification` is one of `"disposable_scratch"`, `"unmodified_clone"`,
    `"modified_working_copy"`, or `"user_work_or_untracked"`.
  """
  if is_disposable:
    return "disposable_scratch", True, ""

  try:
    st = os.lstat(entry_path)
  except OSError:
    return "user_work_or_untracked", False, ""

  is_dir = not stat.S_ISLNK(st.st_mode) and stat.S_ISDIR(st.st_mode)
  if is_dir:
    manifest_path = os.path.join(entry_path, CLONE_MANIFEST_FILENAME)
    sidecar_manifest = ""
  else:
    manifest_path = entry_path + CLONE_MANIFEST_SUFFIX
    sidecar_manifest = manifest_path if os.path.isfile(manifest_path) else ""

  if not os.path.isfile(manifest_path):
    return "user_work_or_untracked", False, sidecar_manifest

  try:
    with open(manifest_path, "r", encoding="utf-8") as f:
      manifest = json.load(f)
  except (OSError, ValueError):
    return "user_work_or_untracked", False, sidecar_manifest

  if not isinstance(manifest, Mapping):
    return "user_work_or_untracked", False, sidecar_manifest
  if int(manifest.get("schema_version") or 0) != 1:
    return "user_work_or_untracked", False, sidecar_manifest
  origin = str(manifest.get("source_origin") or "").strip().lower()
  src_path = str(manifest.get("source_path") or "").strip()
  expected_files = manifest.get("files")
  if (
      origin not in ("windows_file", "linux_upload")
      or not isinstance(expected_files, Mapping)
      or not expected_files
  ):
    return "user_work_or_untracked", False, sidecar_manifest

  # For Windows working copies, the original source must still exist on disk.
  if origin == "windows_file" and (
      not src_path or not os.path.exists(src_path)
  ):
    return "modified_working_copy", False, sidecar_manifest

  # Collect actual files on disk and require an exact unmodified match.
  actual_files: dict[str, tuple[int, int]] = {}
  if is_dir:
    for root_dir, _, filenames in os.walk(entry_path):
      for fname in filenames:
        if fname == CLONE_MANIFEST_FILENAME or fname.endswith(
            CLONE_MANIFEST_SUFFIX
        ):
          continue
        full_p = os.path.join(root_dir, fname)
        try:
          fst = os.lstat(full_p)
        except OSError:
          return "modified_working_copy", False, sidecar_manifest
        if stat.S_ISLNK(fst.st_mode):
          return "modified_working_copy", False, sidecar_manifest
        rel = os.path.relpath(full_p, entry_path).replace("\\", "/")
        actual_files[rel] = (int(fst.st_size), int(fst.st_mtime_ns))
  else:
    actual_files[os.path.basename(entry_path)] = (
        int(st.st_size),
        int(st.st_mtime_ns),
    )

  if set(actual_files.keys()) != set(str(k) for k in expected_files.keys()):
    return "modified_working_copy", False, sidecar_manifest

  for rel, (act_size, act_mtime_ns) in actual_files.items():
    exp = expected_files.get(rel)
    if not isinstance(exp, Mapping):
      return "modified_working_copy", False, sidecar_manifest
    try:
      exp_size = int(exp["size"])
      exp_mtime_ns = int(exp["mtime_ns"])
    except (KeyError, TypeError, ValueError):
      return "modified_working_copy", False, sidecar_manifest
    if (
        act_size != exp_size
        or abs(act_mtime_ns - exp_mtime_ns) > _MTIME_NS_TOLERANCE
    ):
      return "modified_working_copy", False, sidecar_manifest

  return "unmodified_clone", True, sidecar_manifest


def _measure_entry(entry_path: str) -> tuple[int, float]:
  """Returns `(size_bytes, latest_mtime)` without following symlinks."""
  try:
    st = os.lstat(entry_path)
  except OSError:
    return 0, 0.0
  if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
    return int(st.st_size), float(st.st_mtime)

  total_bytes = 0
  latest_mtime = float(st.st_mtime)
  stack = [entry_path]
  while stack:
    cur = stack.pop()
    try:
      with os.scandir(cur) as it:
        for child in it:
          try:
            cst = child.stat(follow_symlinks=False)
          except OSError:
            continue
          if (
              child.name != CLONE_MANIFEST_FILENAME
              and not child.name.endswith(CLONE_MANIFEST_SUFFIX)
              and cst.st_mtime > latest_mtime
          ):
            latest_mtime = float(cst.st_mtime)
          if stat.S_ISLNK(cst.st_mode):
            total_bytes += int(cst.st_size)
          elif stat.S_ISDIR(cst.st_mode):
            stack.append(child.path)
          else:
            total_bytes += int(cst.st_size)
    except OSError:
      continue
  return total_bytes, latest_mtime


def _make_writable_and_retry(func: Any, path: str, exc_info: Any) -> None:
  """Clears read-only bits on stale PDM/Windchill/TC files and retries removal."""
  del exc_info
  try:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
  except OSError:
    pass
  func(path)


def _remove_entry(
    entry_path: str, sidecar_manifest: str = ""
) -> tuple[bool, bool]:
  """Deletes a file or directory tree (plus optional sidecar manifest).

  Args:
    entry_path: Path to the file, symlink, or directory tree to remove.
    sidecar_manifest: Optional sidecar `.gemcad_clone_manifest.json` path to
      remove after `entry_path` is deleted.

  Returns:
    `(deleted, locked)`: `deleted=True` if the entry was removed (or already
    absent), `locked=True` if removal failed due to an OS/permission error such
    as a Windows file lock (`WinError 32`).
  """
  try:
    st = os.lstat(entry_path)
  except FileNotFoundError:
    if sidecar_manifest:
      with contextlib.suppress(OSError):
        os.unlink(sidecar_manifest)
    return True, False
  except OSError:
    return False, True

  try:
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
      try:
        os.unlink(entry_path)
      except PermissionError:
        os.chmod(entry_path, stat.S_IWRITE | stat.S_IREAD)
        os.unlink(entry_path)
    else:
      rm_kwargs: dict[str, Any] = (
          {"onexc": _make_writable_and_retry}
          if sys.version_info >= (3, 12)
          else {"onerror": _make_writable_and_retry}
      )
      shutil.rmtree(entry_path, **rm_kwargs)
    if sidecar_manifest:
      with contextlib.suppress(OSError):
        os.unlink(sidecar_manifest)
    return True, False
  except FileNotFoundError:
    return True, False
  except OSError:
    return False, True


def sweep_sandbox_roots(
    roots: Sequence[str],
    *,
    disposable_roots: Sequence[str] = DEFAULT_DISPOSABLE_SCRATCH_ROOTS,
    max_age_hours: float = DEFAULT_SANDBOX_MAX_AGE_HOURS,
    max_total_mb: float = DEFAULT_SANDBOX_MAX_TOTAL_MB,
    warn_threshold_mb: float = DEFAULT_SANDBOX_WARN_THRESHOLD_MB,
    protected_paths: Sequence[str] = (),
    min_grace_seconds: float = DEFAULT_ACTIVE_GRACE_SECONDS,
    dry_run: bool = False,
    include_modified_sandboxes: bool = False,
    now_epoch: float | None = None,
) -> dict[str, Any]:
  r"""Sweeps eligible sandbox and scratch entries with zero-data-loss guards.

  Entries inside `disposable_roots` (`C:\\cad_pool\\tmp`,
  `C:\\sw_pool\\gemcad_uploads`) and provenance-verified `unmodified_clone`
  entries in the other (sandbox clone) roots are eligible for automatic
  reclamation.
  Modified working copies (`modified_working_copy`) and untracked/legacy
  sandboxes (`user_work_or_untracked`) are NEVER deleted unless
  `include_modified_sandboxes=True` is explicitly passed.

  Args:
    roots: Candidate sandbox/scratch root directories to scan. `%VAR%`
      references are expanded; roots that are not absolute after expansion (such
      as an unset variable) are skipped, as are duplicate roots.
    disposable_roots: Roots treated as guaranteed-disposable scratch.
    max_age_hours: Remove eligible items older than this many hours (`< 0`
      disables age-based pruning).
    max_total_mb: Enforce an LRU total size cap in MiB across eligible items (`<
      0` disables size-cap pruning).
    warn_threshold_mb: Emit `disk_usage_warning` when remaining total bytes
      reach or exceed this threshold in MiB.
    protected_paths: Active session file/directory paths that must never be
      removed.
    min_grace_seconds: Protect any item modified within the last N seconds.
    dry_run: Compute exact before/after metrics and preview list without
      deleting files.
    include_modified_sandboxes: When False (default), strictly preserve
      `modified_working_copy` and `user_work_or_untracked` entries.
    now_epoch: Optional fixed wall-clock timestamp for deterministic tests.

  Returns:
    Structured sweep report dictionary.
  """
  now_ts = float(now_epoch) if now_epoch is not None else time.time()
  age_cutoff_s = float(max_age_hours) * 3600.0 if max_age_hours >= 0 else -1.0
  max_total_bytes = (
      int(float(max_total_mb) * _BYTES_PER_MB) if max_total_mb >= 0 else -1
  )
  warn_bytes = max(0, int(float(warn_threshold_mb) * _BYTES_PER_MB))
  grace_s = max(0.0, float(min_grace_seconds))
  protected_key_list: list[str] = []
  for raw_protected in protected_paths:
    key = _norm_path_key(raw_protected)
    if key:
      protected_key_list.append(key)
    cleaned_protected = str(raw_protected or "").strip()
    if cleaned_protected and os.path.exists(cleaned_protected):
      real_key = _norm_path_key(os.path.realpath(cleaned_protected))
      if real_key and real_key != key:
        protected_key_list.append(real_key)
  protected_keys = tuple(protected_key_list)
  disposable_keys = frozenset(
      k
      for k in (_norm_path_key(_expand_root(p)) for p in disposable_roots)
      if k
  )

  roots_scanned: list[str] = []
  scanned_real_roots: set[str] = set()
  per_root_stats: dict[str, dict[str, Any]] = {}
  items: list[dict[str, Any]] = []

  for raw_root in roots:
    root = _expand_root(raw_root)
    if not root or _has_untrusted_root_reparse(root) or not os.path.isdir(root):
      continue
    root_real = os.path.realpath(root)
    root_dedupe_key = os.path.normcase(root_real)
    if root_dedupe_key in scanned_real_roots:
      continue
    scanned_real_roots.add(root_dedupe_key)
    is_disp = _is_disposable_root(root, disposable_keys)
    roots_scanned.append(root)
    per_root_stats[root] = {
        "tier": "disposable_scratch" if is_disp else "sandbox_clones",
        "before_bytes": 0,
        "reclaimed_bytes": 0,
        "deleted_count": 0,
        "remaining_items": 0,
        "preserved_user_work_count": 0,
    }
    try:
      top_entries = list(os.scandir(root))
    except OSError:
      continue

    candidates: list[str] = []
    for entry in top_entries:
      if entry.name == CLONE_MANIFEST_FILENAME or entry.name.endswith(
          CLONE_MANIFEST_SUFFIX
      ):
        continue
      try:
        is_link = entry.is_symlink()
        is_dir = not is_link and entry.is_dir(follow_symlinks=False)
      except OSError:
        continue
      if is_dir and not is_disp and _WORKER_CONTAINER_RE.match(entry.name):
        try:
          with os.scandir(entry.path) as sub_it:
            for sub in sub_it:
              if sub.name == CLONE_MANIFEST_FILENAME or sub.name.endswith(
                  CLONE_MANIFEST_SUFFIX
              ):
                continue
              candidates.append(sub.path)
        except OSError:
          continue
      else:
        candidates.append(entry.path)

    for cand_path in candidates:
      cand_real = os.path.realpath(cand_path)
      if not os.path.islink(cand_path) and not _is_within_root(
          cand_real, root_real
      ):
        continue
      size_bytes, latest_mtime = _measure_entry(cand_path)
      age_s = max(0.0, now_ts - latest_mtime) if latest_mtime > 0 else 0.0
      is_protected = (
          (grace_s > 0.0 and age_s < grace_s)
          or _is_path_protected(cand_path, protected_keys)
          or _is_path_protected(cand_real, protected_keys)
      )
      classification, safe_auto, sidecar = _classify_sandbox_entry(
          cand_path, is_disposable=is_disp
      )
      eligible = (not is_protected) and (
          safe_auto or include_modified_sandboxes
      )
      per_root_stats[root]["before_bytes"] += size_bytes
      items.append({
          "root": root,
          "path": cand_path,
          "size_bytes": size_bytes,
          "mtime": latest_mtime,
          "age_s": age_s,
          "protected": is_protected,
          "classification": classification,
          "safe_to_auto_delete": safe_auto,
          "sidecar_manifest": sidecar,
          "eligible": eligible,
          "deleted": False,
          "locked": False,
      })

  before_bytes = sum(int(it["size_bytes"]) for it in items)
  reclaimed_bytes = 0
  deleted_by_age = 0
  deleted_by_size_cap = 0
  locked_skipped = 0
  deleted_items: list[str] = []

  def _try_delete(item: dict[str, Any], reason: str) -> bool:
    nonlocal reclaimed_bytes, deleted_by_age, deleted_by_size_cap, locked_skipped
    if dry_run:
      item["deleted"] = True
      reclaimed_bytes += int(item["size_bytes"])
      per_root_stats[item["root"]]["reclaimed_bytes"] += int(item["size_bytes"])
      per_root_stats[item["root"]]["deleted_count"] += 1
      if reason == "age":
        deleted_by_age += 1
      else:
        deleted_by_size_cap += 1
      if len(deleted_items) < _MAX_REPORTED_DELETED_ITEMS:
        deleted_items.append(str(item["path"]))
      return True
    ok, locked = _remove_entry(
        str(item["path"]), sidecar_manifest=str(item["sidecar_manifest"] or "")
    )
    if ok:
      item["deleted"] = True
      reclaimed_bytes += int(item["size_bytes"])
      per_root_stats[item["root"]]["reclaimed_bytes"] += int(item["size_bytes"])
      per_root_stats[item["root"]]["deleted_count"] += 1
      if reason == "age":
        deleted_by_age += 1
      else:
        deleted_by_size_cap += 1
      if len(deleted_items) < _MAX_REPORTED_DELETED_ITEMS:
        deleted_items.append(str(item["path"]))
      return True
    if locked:
      item["locked"] = True
      locked_skipped += 1
    return False

  # Pass 1: Age TTL pruning on eligible items only.
  if age_cutoff_s >= 0.0:
    for item in items:
      if not item["eligible"]:
        continue
      if float(item["age_s"]) >= age_cutoff_s:
        _try_delete(item, "age")

  # Pass 2: LRU size-cap pruning on remaining eligible items only.
  remaining_bytes = max(0, before_bytes - reclaimed_bytes)
  if max_total_bytes >= 0 and remaining_bytes > max_total_bytes:
    survivors = [
        it
        for it in items
        if not it["deleted"] and it["eligible"] and not it["locked"]
    ]
    survivors.sort(key=lambda it: float(it["mtime"]))
    for item in survivors:
      if remaining_bytes <= max_total_bytes:
        break
      if _try_delete(item, "size_cap"):
        remaining_bytes = max(0, remaining_bytes - int(item["size_bytes"]))

  protected_skipped = sum(1 for it in items if it["protected"])
  preserved_user_work_items = [
      it for it in items if not it["deleted"] and not it["safe_to_auto_delete"]
  ]
  preserved_user_work_bytes = sum(
      int(it["size_bytes"]) for it in preserved_user_work_items
  )
  for item in items:
    if not item["deleted"]:
      per_root_stats[item["root"]]["remaining_items"] += 1
      if not item["safe_to_auto_delete"]:
        per_root_stats[item["root"]]["preserved_user_work_count"] += 1

  per_root_out: dict[str, dict[str, Any]] = {}
  for root, stats in per_root_stats.items():
    b_bytes = int(stats["before_bytes"])
    r_bytes = int(stats["reclaimed_bytes"])
    a_bytes = max(0, b_bytes - r_bytes)
    per_root_out[root] = {
        "tier": stats["tier"],
        "before_mb": round(b_bytes / _BYTES_PER_MB, 2),
        "after_mb": round(a_bytes / _BYTES_PER_MB, 2),
        "reclaimed_mb": round(r_bytes / _BYTES_PER_MB, 2),
        "deleted_count": int(stats["deleted_count"]),
        "remaining_items": int(stats["remaining_items"]),
        "preserved_user_work_count": int(stats["preserved_user_work_count"]),
    }

  entries_preview: list[dict[str, Any]] = []
  if dry_run:
    by_size = sorted(items, key=lambda it: int(it["size_bytes"]), reverse=True)
    for it in by_size[:_MAX_PREVIEW_ITEMS]:
      entries_preview.append({
          "path": it["path"],
          "size_mb": round(int(it["size_bytes"]) / _BYTES_PER_MB, 2),
          "age_hours": round(float(it["age_s"]) / 3600.0, 1),
          "classification": it["classification"],
          "safe_to_auto_delete": bool(it["safe_to_auto_delete"]),
          "would_delete": bool(it["deleted"]),
      })

  after_bytes = max(0, before_bytes - reclaimed_bytes)
  after_mb = round(after_bytes / _BYTES_PER_MB, 2)
  preserved_mb = round(preserved_user_work_bytes / _BYTES_PER_MB, 2)
  disk_usage_warning = ""
  if warn_bytes > 0 and after_bytes >= warn_bytes:
    disk_usage_warning = (
        f"Windows GemCAD temp/sandbox folders are using {after_mb:.0f} MB"
        f" ({len(preserved_user_work_items)} modified or untracked items,"
        f" {preserved_mb:.0f} MB, were preserved so no user work is lost)."
        " Run gemcad_session(action='cleanup_sandboxes', dry_run=True) to"
        " review and clean up."
    )

  return {
      "status": "ok",
      "dry_run": bool(dry_run),
      "include_modified_sandboxes": bool(include_modified_sandboxes),
      "roots_scanned": roots_scanned,
      "items_scanned": len(items),
      "before_bytes": before_bytes,
      "before_mb": round(before_bytes / _BYTES_PER_MB, 2),
      "after_bytes": after_bytes,
      "after_mb": after_mb,
      "reclaimed_bytes": reclaimed_bytes,
      "reclaimed_mb": round(reclaimed_bytes / _BYTES_PER_MB, 2),
      "deleted_count": deleted_by_age + deleted_by_size_cap,
      "deleted_by_age_count": deleted_by_age,
      "deleted_by_size_cap_count": deleted_by_size_cap,
      "protected_skipped_count": protected_skipped,
      "locked_skipped_count": locked_skipped,
      "preserved_user_work_count": len(preserved_user_work_items),
      "preserved_user_work_bytes": preserved_user_work_bytes,
      "preserved_user_work_mb": preserved_mb,
      "disk_usage_warning": disk_usage_warning,
      "deleted_items": deleted_items,
      "entries_preview": entries_preview,
      "per_root": per_root_out,
      "policy": {
          "max_age_hours": float(max_age_hours),
          "max_total_mb": float(max_total_mb),
          "warn_threshold_mb": float(warn_threshold_mb),
          "min_grace_seconds": grace_s,
          "include_modified_sandboxes": bool(include_modified_sandboxes),
      },
  }


def _compact_python_for_wire(source: str) -> str:
  """Strips docstrings/type annotations via AST to stay well under Uplink caps."""
  try:
    tree = ast.parse(source)
  except SyntaxError:
    return source

  class _StripAnnotations(ast.NodeTransformer):
    """AST transformer that strips type annotations and typing-only imports."""

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST | None:  # pylint: disable=invalid-name
      self.generic_visit(node)
      if node.value is None:
        return None
      return ast.copy_location(
          ast.Assign(targets=[node.target], value=node.value), node
      )

    def visit_ImportFrom(self, node: ast.ImportFrom) -> ast.AST | None:  # pylint: disable=invalid-name
      if node.module in ("__future__", "typing"):
        return None
      return node

  tree = _StripAnnotations().visit(tree)
  priv_map: dict[str, str] = {}
  for stmt in tree.body:
    if (
        isinstance(stmt, ast.FunctionDef)
        and stmt.name.startswith("_")
        and not stmt.name.startswith("__")
        and not stmt.name.startswith("_GEMCAD_")
    ):
      priv_map[stmt.name] = f"_f{len(priv_map)}"
    elif isinstance(stmt, ast.Assign):
      for target in stmt.targets:
        if (
            isinstance(target, ast.Name)
            and target.id.startswith("_")
            and not target.id.startswith("__")
            and not target.id.startswith("_GEMCAD_")
        ):
          priv_map[target.id] = f"_c{len(priv_map)}"
  for node in ast.walk(tree):
    if isinstance(
        node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    ):
      if (
          node.body
          and isinstance(node.body[0], ast.Expr)
          and isinstance(node.body[0].value, ast.Constant)
          and isinstance(node.body[0].value.value, str)
      ):
        if len(node.body) > 1:
          node.body.pop(0)
        else:
          node.body[0] = ast.Pass()
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
      if node.name in priv_map:
        node.name = priv_map[node.name]
      node.returns = None
      for arg in (
          list(node.args.posonlyargs)
          + list(node.args.args)
          + list(node.args.kwonlyargs)
      ):
        arg.annotation = None
      if node.args.vararg is not None:
        node.args.vararg.annotation = None
      if node.args.kwarg is not None:
        node.args.kwarg.annotation = None
    elif isinstance(node, ast.Name) and node.id in priv_map:
      node.id = priv_map[node.id]
  ast.fix_missing_locations(tree)
  unparsed = ast.unparse(tree)
  tokens_out: list[str] = []
  indent = 0
  prev_type: int | None = None
  prev_str = ""
  at_bol = True
  for tok in tokenize.generate_tokens(io.StringIO(unparsed).readline):
    tt, ts = tok.type, tok.string
    if tt in (
        tokenize.ENCODING,
        tokenize.ENDMARKER,
        tokenize.COMMENT,
        tokenize.NL,
    ):
      continue
    if tt == tokenize.INDENT:
      indent += 1
      continue
    if tt == tokenize.DEDENT:
      indent -= 1
      continue
    if tt == tokenize.NEWLINE:
      tokens_out.append("\n")
      at_bol = True
      prev_type = tt
      prev_str = ts
      continue
    if at_bol:
      if indent:
        tokens_out.append("\t" * indent)
      at_bol = False
    elif (
        prev_type in (tokenize.NAME, tokenize.NUMBER, tokenize.STRING)
        and tt in (tokenize.NAME, tokenize.NUMBER, tokenize.STRING)
    ) or (prev_str == "return" and tt != tokenize.NEWLINE):
      tokens_out.append(" ")
    tokens_out.append(ts)
    prev_type = tt
    prev_str = ts
  return "".join(tokens_out)


def build_windows_sweep_script(
    *,
    roots: Sequence[str] = DEFAULT_WINDOWS_SANDBOX_ROOTS,
    disposable_roots: Sequence[str] = DEFAULT_DISPOSABLE_SCRATCH_ROOTS,
    max_age_hours: float = DEFAULT_SANDBOX_MAX_AGE_HOURS,
    max_total_mb: float = DEFAULT_SANDBOX_MAX_TOTAL_MB,
    warn_threshold_mb: float = DEFAULT_SANDBOX_WARN_THRESHOLD_MB,
    protected_paths: Sequence[str] = (),
    min_grace_seconds: float = DEFAULT_ACTIVE_GRACE_SECONDS,
    dry_run: bool = False,
    include_modified_sandboxes: bool = False,
) -> str:
  """Builds a compact stdlib-only Python script to run the sweep on Windows.

  Kept compact so base64-encoded UTF-16LE PowerShell payloads stay comfortably
  below Windows CreateProcess and Uplink v2 command-line limits (~24,000 chars).

  Args:
    roots: Windows sandbox/temp root directories to scan. `%VAR%` references are
      expanded on the Windows host that runs the script.
    disposable_roots: Roots treated as guaranteed-disposable scratch.
    max_age_hours: Age threshold in hours (`< 0` disables age pruning).
    max_total_mb: Total size cap in MiB (`< 0` disables size-cap pruning).
    warn_threshold_mb: Disk-usage warning threshold in MiB.
    protected_paths: Active paths to skip during sweeping.
    min_grace_seconds: Minimum modification grace period in seconds.
    dry_run: Inspect and compute reclaimable space without deleting.
    include_modified_sandboxes: When False (default), strictly preserve modified
      or untracked sandbox entries.

  Returns:
    Self-contained Python source string printing `_SWEEP_JSON_MARKER` + JSON.
  """
  raw_script = script_loader.render_python_script(
      "windows_sandbox_sweep.py",
      config={
          "marker": _SWEEP_JSON_MARKER,
          "roots": [str(r) for r in roots if str(r).strip()],
          "disp": [str(r) for r in disposable_roots if str(r).strip()],
          "max_age_hours": float(max_age_hours),
          "max_total_mb": float(max_total_mb),
          "warn_mb": float(warn_threshold_mb),
          "protected": [str(p) for p in protected_paths if str(p).strip()],
          "grace_s": max(0.0, float(min_grace_seconds)),
          "dry_run": bool(dry_run),
          "inc_mod": bool(include_modified_sandboxes),
      },
      subdir="remote_scripts",
      anchor_file=__file__,
  )
  wire_script = _compact_python_for_wire(raw_script)
  compressed_b85 = base64.b85encode(
      zlib.compress(wire_script.encode("utf-8"), level=9)
  ).decode("ascii")
  return (
      "import base64,zlib;"
      f"exec(zlib.decompress(base64.b85decode({compressed_b85!r})).decode('utf-8'))\n"
  )


def collect_active_sandbox_paths(hub: Any) -> list[str]:
  """Collects active Windows sandbox/working-copy paths from live hub sessions.

  Strictly reads in-memory session state without issuing any network or CAD
  RPCs so sweeps never stall interactive tools.

  Args:
    hub: Active `GemCadHub` instance (or `None`).

  Returns:
    Sorted list of unique non-empty active Windows paths.
  """
  if hub is None:
    return []
  adapters_map = getattr(hub, "adapters", None)
  if not isinstance(adapters_map, Mapping):
    return []
  found: set[str] = set()
  path_attrs = (
      "_active_part_path",
      "active_part_path",
      "_headless_sandbox_last_part",
      "headless_sandbox_last_part",
      "_remote_session_dir",
      "_working_copy_dir",
      "_sandbox_dir",
      "_source_project_path",
      "active_board_path",
      "_active_board_path",
      "_active_board",
  )

  def _maybe_add(raw: Any) -> None:
    if not isinstance(raw, str):
      return
    cleaned = raw.strip()
    path_key = _norm_path_key(cleaned)
    if cleaned and (
        "gemcad_sandboxes" in path_key
        or "gemcad/sandboxes" in path_key
        or "gemcad_uploads" in path_key
        or "cad_pool/tmp" in path_key
    ):
      found.add(cleaned)

  for adapter in list(adapters_map.values()):
    for map_attr in ("_sessions", "_bg_sessions"):
      sessions_map = getattr(adapter, map_attr, None)
      if not isinstance(sessions_map, Mapping):
        continue
      for sess in list(sessions_map.values()):
        inner = getattr(sess, "session", None)
        objs = (
            (sess, inner)
            if inner is not None and inner is not sess
            else (sess,)
        )
        for obj in objs:
          for attr in path_attrs:
            _maybe_add(getattr(obj, attr, ""))
          active_jobs = getattr(obj, "_active_export_jobs", None)
          if isinstance(active_jobs, Mapping):
            for job in list(active_jobs.values()):
              if isinstance(job, Mapping):
                _maybe_add(job.get("win_sandbox_dir", ""))
                _maybe_add(job.get("win_output_dir", ""))
  return sorted(found)


def _record_last_sweep_summary(
    result: Mapping[str, Any], *, trigger: str
) -> None:
  """Caches a compact summary of the latest sweep for zero-RPC status output."""
  global _LAST_SWEEP_SUMMARY
  if result.get("status") != "ok":
    return
  summary: dict[str, Any] = {
      "last_sweep_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
      "trigger": trigger,
      "dry_run": bool(result.get("dry_run", False)),
      "before_mb": result.get("before_mb", 0.0),
      "after_mb": result.get("after_mb", 0.0),
      "reclaimed_mb": result.get("reclaimed_mb", 0.0),
      "deleted_count": int(result.get("deleted_count", 0)),
      "locked_skipped_count": int(result.get("locked_skipped_count", 0)),
      "protected_skipped_count": int(result.get("protected_skipped_count", 0)),
      "preserved_user_work_count": int(
          result.get("preserved_user_work_count", 0)
      ),
      "preserved_user_work_mb": result.get("preserved_user_work_mb", 0.0),
      "policy": dict(result.get("policy") or {}),
  }
  warning = str(result.get("disk_usage_warning") or "").strip()
  if warning:
    summary["disk_usage_warning"] = warning
  with _SWEEP_STATE_LOCK:
    _LAST_SWEEP_SUMMARY = summary


def get_last_sweep_summary() -> dict[str, Any] | None:
  """Returns the cached summary of the latest Windows sandbox sweep, or `None` if no sweep has run."""
  with _SWEEP_STATE_LOCK:
    return (
        dict(_LAST_SWEEP_SUMMARY) if _LAST_SWEEP_SUMMARY is not None else None
    )


def _reset_sweep_state_for_tests() -> None:
  """Resets module-level sweep throttle and cache state for unit tests."""
  global _LAST_AUTO_SWEEP_MONOTONIC, _AUTO_SWEEP_IN_FLIGHT, _LAST_SWEEP_SUMMARY
  with _SWEEP_STATE_LOCK:
    _LAST_AUTO_SWEEP_MONOTONIC = 0.0
    _AUTO_SWEEP_IN_FLIGHT = False
    _LAST_SWEEP_SUMMARY = None


def _parse_sweep_stdout(stdout: str) -> dict[str, Any] | None:
  """Extracts the JSON payload emitted after `_SWEEP_JSON_MARKER`."""
  for line in reversed(str(stdout or "").splitlines()):
    if _SWEEP_JSON_MARKER in line:
      payload = line.split(_SWEEP_JSON_MARKER, 1)[1].strip()
      with contextlib.suppress(json.JSONDecodeError, ValueError):
        parsed = json.loads(payload)
        if isinstance(parsed, dict):
          return parsed
  return None


def cleanup_windows_sandboxes(
    hub: Any = None,
    *,
    dry_run: bool = True,
    include_modified_sandboxes: bool = False,
    max_age_hours: float | None = None,
    max_total_mb: float | None = None,
    warn_threshold_mb: float | None = None,
    min_grace_seconds: float | None = None,
    roots: Sequence[str] = DEFAULT_WINDOWS_SANDBOX_ROOTS,
    disposable_roots: Sequence[str] = DEFAULT_DISPOSABLE_SCRATCH_ROOTS,
    explicit_config_path: str = "",
    timeout_s: float = DEFAULT_SWEEP_TIMEOUT_S,
    trigger: str = "manual",
) -> dict[str, Any]:
  """Inspects or sweeps Windows CAD/ECAD sandboxes with zero-data-loss guards.

  Defaults to `dry_run=True` and `include_modified_sandboxes=False` so manual
  calls preview every folder and classification first, and non-dry-run sweeps
  only delete disposable scratch and provenance-verified unmodified clones
  unless `include_modified_sandboxes=True` is explicitly requested.

  Args:
    hub: Optional active `GemCadHub` used to protect in-flight sandbox paths.
    dry_run: When True (default), inspects usage and preview entries without
      deleting files.
    include_modified_sandboxes: When False (default), never deletes modified
      working copies or untracked sandboxes.
    max_age_hours: Age threshold in hours; defaults to
      `GEMCAD_SANDBOX_MAX_AGE_HOURS` or 48h.
    max_total_mb: LRU total size cap in MiB; defaults to
      `GEMCAD_SANDBOX_MAX_TOTAL_MB` or 3072 MiB.
    warn_threshold_mb: Disk-usage warning threshold in MiB; defaults to
      `GEMCAD_SANDBOX_WARN_THRESHOLD_MB` or 2048 MiB.
    min_grace_seconds: Recent-modification protection window. Defaults to 0s
      when `max_age_hours == 0` on a manual sweep, else 300s.
    roots: Windows sandbox/temp roots to sweep.
    disposable_roots: Roots treated as guaranteed-disposable scratch.
    explicit_config_path: Optional override path to `gemcad.json`.
    timeout_s: Bounded timeout for the remote Windows sweep command.
    trigger: Label recorded in the cached summary (`"manual"` or `"auto"`).

  Returns:
    Structured sweep result dictionary (or `status="skipped"` if Windows is not
    currently connected).
  """
  if max_age_hours is not None:
    eff_age = float(max_age_hours)
  else:
    eff_age = _env_float(
        "GEMCAD_SANDBOX_MAX_AGE_HOURS", DEFAULT_SANDBOX_MAX_AGE_HOURS
    )
  if max_total_mb is not None:
    eff_max_mb = float(max_total_mb)
  else:
    eff_max_mb = _env_float(
        "GEMCAD_SANDBOX_MAX_TOTAL_MB", DEFAULT_SANDBOX_MAX_TOTAL_MB
    )
  if warn_threshold_mb is not None:
    eff_warn_mb = float(warn_threshold_mb)
  else:
    eff_warn_mb = _env_float(
        "GEMCAD_SANDBOX_WARN_THRESHOLD_MB", DEFAULT_SANDBOX_WARN_THRESHOLD_MB
    )
  if min_grace_seconds is not None:
    eff_grace = max(0.0, float(min_grace_seconds))
  elif trigger == "manual" and eff_age == 0.0:
    eff_grace = 0.0
  else:
    eff_grace = DEFAULT_ACTIVE_GRACE_SECONDS

  # Automatic background sweeps NEVER delete modified or untracked user work.
  eff_inc_mod = bool(include_modified_sandboxes) if trigger != "auto" else False

  reach = windows_bootstrap.check_windows_transport_fast_reachable(
      explicit_config_path
  )
  transport = str(reach.get("transport") or "")
  if not reach.get("reachable") or transport not in _SUPPORTED_TRANSPORTS:
    return {
        "status": "skipped",
        "reason": str(reach.get("reason") or "windows_not_connected"),
        "transport": transport,
        "windows_host": str(reach.get("windows_host") or ""),
        "message": (
            "Windows CAD workstation is not currently connected; run"
            " `gemcad-connect` on Windows to inspect or clean Windows sandbox"
            " directories."
        ),
    }

  protected = collect_active_sandbox_paths(hub)
  cfg = windows_bootstrap.load_gemcad_config(
      explicit_config_path, allow_benchmark_autodetect=False
  )
  if cfg.is_local_windows:
    res = sweep_sandbox_roots(
        roots,
        disposable_roots=disposable_roots,
        max_age_hours=eff_age,
        max_total_mb=eff_max_mb,
        warn_threshold_mb=eff_warn_mb,
        protected_paths=protected,
        min_grace_seconds=eff_grace,
        dry_run=dry_run,
        include_modified_sandboxes=eff_inc_mod,
    )
    res["transport"] = "local_windows"
    res["windows_host"] = cfg.windows_host or "localhost"
    _record_last_sweep_summary(res, trigger=trigger)
    return res

  script = build_windows_sweep_script(
      roots=roots,
      disposable_roots=disposable_roots,
      max_age_hours=eff_age,
      max_total_mb=eff_max_mb,
      warn_threshold_mb=eff_warn_mb,
      protected_paths=protected,
      min_grace_seconds=eff_grace,
      dry_run=dry_run,
      include_modified_sandboxes=eff_inc_mod,
  )
  rpc_res = windows_bootstrap.run_remote_windows_python(
      cfg, script, timeout_s=timeout_s
  )
  parsed = _parse_sweep_stdout(str(rpc_res.get("stdout") or ""))
  if parsed is not None:
    parsed["transport"] = str(rpc_res.get("transport") or transport)
    parsed["windows_host"] = str(
        reach.get("windows_host") or cfg.windows_host or ""
    )
    _record_last_sweep_summary(parsed, trigger=trigger)
    return parsed

  return {
      "status": "error",
      "transport": str(rpc_res.get("transport") or transport),
      "windows_host": str(reach.get("windows_host") or cfg.windows_host or ""),
      "returncode": rpc_res.get("returncode", -1),
      "error": (
          str(rpc_res.get("stderr") or "").strip()
          or "Windows sandbox sweep did not return a JSON summary."
      ),
  }


def maybe_auto_sweep_windows_sandboxes(
    hub: Any = None,
    *,
    explicit_config_path: str = "",
    min_interval_s: float | None = None,
    now_monotonic: float | None = None,
) -> dict[str, Any] | None:
  r"""Runs a throttled zero-data-loss background Windows sweep if due.

  Reclaims ONLY guaranteed-disposable scratch (`C:\\cad_pool\\tmp`,
  `C:\\sw_pool\\gemcad_uploads`) and provenance-verified `unmodified_clone`
  entries while measuring remaining sandbox disk usage for status warnings.
  NEVER deletes modified working copies or untracked user files.

  Args:
    hub: Optional active `GemCadHub` for active-path protection.
    explicit_config_path: Optional override path to `gemcad.json`.
    min_interval_s: Override minimum interval between automatic sweeps.
    now_monotonic: Optional monotonic clock timestamp for deterministic tests.

  Returns:
    Sweep result dictionary when a sweep executed, or `None` when skipped.
  """
  global _LAST_AUTO_SWEEP_MONOTONIC, _AUTO_SWEEP_IN_FLIGHT
  if not _auto_sweep_enabled():
    return None
  if min_interval_s is not None:
    interval_s = max(0.0, float(min_interval_s))
  else:
    interval_s = _env_float(
        "GEMCAD_SANDBOX_SWEEP_INTERVAL_S", DEFAULT_AUTO_SWEEP_INTERVAL_S
    )
  now_m = (
      float(now_monotonic) if now_monotonic is not None else time.monotonic()
  )
  with _SWEEP_STATE_LOCK:
    if _AUTO_SWEEP_IN_FLIGHT:
      return None
    if (
        _LAST_AUTO_SWEEP_MONOTONIC > 0.0
        and (now_m - _LAST_AUTO_SWEEP_MONOTONIC) < interval_s
    ):
      return None
    _AUTO_SWEEP_IN_FLIGHT = True
    _LAST_AUTO_SWEEP_MONOTONIC = now_m

  try:
    res = cleanup_windows_sandboxes(
        hub,
        dry_run=False,
        include_modified_sandboxes=False,
        explicit_config_path=explicit_config_path,
        timeout_s=15.0,
        trigger="auto",
    )
    if res.get("status") == "skipped":
      return None
    return res
  except Exception:  # pylint: disable=broad-exception-caught
    return None
  finally:
    with _SWEEP_STATE_LOCK:
      _AUTO_SWEEP_IN_FLIGHT = False
