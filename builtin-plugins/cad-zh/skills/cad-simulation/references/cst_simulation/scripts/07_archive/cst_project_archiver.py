#!/usr/bin/env python3
"""CST Studio Suite Project Archiver & Cleanup Utility (07_archive).

Saves the CST project into a packed `.cst` archive (optionally excluding bulky
3D field results) and cleanly closes the `Project` and `DesignEnvironment`.
"""

import os
import struct
import time
from typing import Any
import zlib


def write_cst_archive(
    cst_path: str,
    entries_dict: dict[str, bytes],
    meta_dict: dict[str, tuple[int, int, int, int, int, int]] | None = None,
) -> None:
  r"""Writes a CST DE\x03\x04 (34B LH) / DE\x01\x02 (50B CD) packed .cst archive."""
  meta_dict = meta_dict or {}
  out_chunks = []
  cd_chunks = []
  offset = 0
  total_entries = 0
  for fname, content in entries_dict.items():
    fn_bytes = fname.encode("utf-8")
    ver_made, ver_ext, flags, comp, ts1, ts2 = meta_dict.get(
        fname, (20, 20, 0, 8, int(time.time()), 0)
    )
    crc = zlib.crc32(content) & 0xFFFFFFFF
    usize = len(content)
    if comp == 8 and usize > 0:
      co = zlib.compressobj(zlib.Z_DEFAULT_COMPRESSION, zlib.DEFLATED, -15)
      raw_bytes = co.compress(content) + co.flush()
    else:
      comp = 0
      raw_bytes = content
    csize = len(raw_bytes)
    lh = struct.pack(
        "<4sHHHIIIIIHH",
        b"DE\x03\x04",
        ver_ext,
        flags,
        comp,
        ts1,
        ts2,
        crc,
        csize,
        usize,
        len(fn_bytes),
        0,
    )
    out_chunks.extend([lh, fn_bytes, raw_bytes])
    cd = struct.pack(
        "<4sHHHHIIIIIHHHHHII",
        b"DE\x01\x02",
        ver_made,
        ver_ext,
        flags,
        comp,
        ts1,
        ts2,
        crc,
        csize,
        usize,
        len(fn_bytes),
        0,
        0,
        0,
        0,
        0,
        offset,
    )
    cd_chunks.extend([cd, fn_bytes])
    offset += len(lh) + len(fn_bytes) + csize
    total_entries += 1

  cd_data = b"".join(cd_chunks)
  eocd = struct.pack(
      "<4sHHHHIIH",
      b"PK\x05\x06",
      0,
      0,
      total_entries,
      total_entries,
      len(cd_data),
      offset,
      0,
  )
  with open(cst_path, "wb") as f:
    for ch in out_chunks:
      f.write(ch)
    f.write(cd_data)
    f.write(eocd)


def save_and_close_project(
    de: Any,
    prj: Any,
    output_cst_path: str,
    include_results: bool = False,
    close_environment: bool = True,
) -> dict[str, Any]:
  """Saves the project to `output_cst_path` and closes the session cleanly."""
  os.makedirs(os.path.dirname(os.path.abspath(output_cst_path)), exist_ok=True)
  prj.save(
      output_cst_path,
      include_results=include_results,
      allow_overwrite=True,
  )
  folder_path = prj.folder()
  prj.close()
  if close_environment:
    de.close()
  return {
      "saved_cst_path": output_cst_path,
      "unpacked_folder": folder_path,
      "cst_size_bytes": (
          os.path.getsize(output_cst_path)
          if os.path.isfile(output_cst_path)
          else 0
      ),
  }
