"""Remote Windows Altium export artifact, trace-tail, and zip collector.

Executed on Windows hosts inside Altium runner/poll scripts via
`script_loader.load_script_source("altium_collect_artifacts.py", ...)`.
Uses pure stdlib only so it runs cleanly on any remote Python runtime.
"""

import base64
import hashlib
import io
import os
from typing import Any
import zipfile

__all__ = ("collect_altium_artifacts", "_collect_altium_artifacts")


def collect_altium_artifacts(
    out_dst: str,
    *,
    is_terminal: bool,
    sentinel_detected: bool,
    pull_artifacts: bool,
    max_pull_bytes: int,
    max_non_terminal_entries: int = 200,
) -> tuple[list[dict[str, Any]], dict[str, str], str, list[dict[str, Any]]]:
  """Collects artifact metadata, partial text log tails, and zipped exports.

  On non-terminal status polls (`is_terminal=False`), avoids recursive
  `os.walk` over deep ODB++/Gerber directory trees and lists only top-level
  regular files up to `max_non_terminal_entries` so polls stay lightweight.
  Full recursive walks, SHA-256 hashing, log tailing, and zip archiving run
  strictly when `is_terminal=True`.

  Args:
    out_dst: Remote export output directory path to inspect.
    is_terminal: True when the job has finished, timed out, or been cancelled.
    sentinel_detected: True when the completion sentinel JSON was written.
    pull_artifacts: Whether to bundle exported files as a base64 ZIP archive.
    max_pull_bytes: Maximum allowed raw/compressed byte budget for ZIP pull.
    max_non_terminal_entries: Cap on shallow top-level files listed during
      non-terminal polls.

  Returns:
    4-tuple `(artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped)`.
  """
  artifacts: list[dict[str, Any]] = []
  artifact_log_tails: dict[str, str] = {}
  pulled_zip_b64 = ""
  pulled_skipped: list[dict[str, Any]] = []
  file_entries: list[tuple[int, str, str, str]] = []

  if os.path.isdir(out_dst):
    if not is_terminal:
      cap = max(1, int(max_non_terminal_entries or 200))
      try:
        entries = sorted(os.scandir(out_dst), key=lambda e: e.name)
      except OSError:
        entries = []
      for entry in entries:
        if len(artifacts) >= cap:
          break
        try:
          if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
            continue
          sz = int(entry.stat(follow_symlinks=False).st_size)
          fn = entry.name
          fp = entry.path
          artifacts.append({
              "path": fp,
              "relative_path": fn,
              "filename": fn,
              "size_bytes": sz,
          })
          file_entries.append((sz, fn, fp, fn))
        except OSError:
          pass
    else:
      for root_d, _, files in os.walk(out_dst):
        for fn in sorted(files):
          fp = os.path.join(root_d, fn)
          if os.path.islink(fp):
            continue
          try:
            rel_p = os.path.relpath(fp, out_dst).replace("\\", "/")
            sz = os.path.getsize(fp)
            item: dict[str, Any] = {
                "path": fp,
                "relative_path": rel_p,
                "filename": fn,
                "size_bytes": sz,
            }
            h_obj = hashlib.sha256()
            with open(fp, "rb") as afh:
              while True:
                blk = afh.read(65536)
                if not blk:
                  break
                h_obj.update(blk)
            item["sha256"] = h_obj.hexdigest()
            artifacts.append(item)
            file_entries.append((sz, rel_p, fp, fn))
          except OSError:
            pass

  if is_terminal and (not sentinel_detected) and file_entries:

    def _diag_prio(entry: tuple[int, str, str, str]) -> tuple[int, str]:
      low = entry[3].lower()
      if "trace" in low:
        return (0, low)
      if "status" in low or "error" in low:
        return (1, low)
      if low.endswith(".log"):
        return (2, low)
      return (3, low)

    for sz, rel_p, fp, fn in sorted(file_entries, key=_diag_prio):
      if len(artifact_log_tails) >= 4:
        break
      low = fn.lower()
      if not (low.endswith(".txt") or low.endswith(".log")):
        continue
      if sz <= 0 or sz > 262144:
        continue
      try:
        with open(fp, "r", encoding="utf-8", errors="replace") as tfh:
          tail_txt = tfh.read()[-1200:].strip()
        if tail_txt:
          artifact_log_tails[rel_p] = tail_txt
      except OSError:
        pass

  if is_terminal and pull_artifacts and file_entries:
    limit = max(0, int(max_pull_bytes or 0))
    if limit > 0:
      buf = io.BytesIO()
      total_raw = 0
      with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for sz, rel_p, fp, _ in sorted(
            file_entries, key=lambda e: (e[0], e[1])
        ):
          if sz > limit or (total_raw + sz) > (limit * 4):
            pulled_skipped.append({
                "relative_path": rel_p,
                "size_bytes": sz,
                "reason": "size_limit",
            })
            continue
          try:
            zf.write(fp, arcname=rel_p)
            total_raw += sz
          except OSError:
            pass
      z_bytes = buf.getvalue()
      if len(z_bytes) <= limit:
        pulled_zip_b64 = base64.b64encode(z_bytes).decode("ascii")
      else:
        pulled_skipped.append({
            "relative_path": "*",
            "size_bytes": len(z_bytes),
            "reason": "archive_exceeds_limit",
        })

  return artifacts, artifact_log_tails, pulled_zip_b64, pulled_skipped


_collect_altium_artifacts = collect_altium_artifacts
