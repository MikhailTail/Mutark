#!/usr/bin/env python3
r"""In-Memory Read-Only Inspector for Archived .cst Projects (01_launch_session).

Parses CST Studio Suite's custom DE\x03\x04 (34-byte Local Header) and
DE\x01\x02 (50-byte Central Directory Header) container format in memory
without unpacking or copying the .cst file.
"""

import argparse
import collections
import json
import re
import struct
from typing import Any
import zlib


def read_cst_archive_in_memory(cst_path: str) -> dict[str, bytes]:
  """Reads all internal entries of an archived .cst file in memory."""
  with open(cst_path, "rb") as f:
    data = f.read()
  eocd_pos = data.rfind(b"PK\x05\x06")
  if eocd_pos < 0:
    raise ValueError(f"EOCD signature PK\\x05\\x06 not found in {cst_path}")
  _, _, _, _, cd_size, cd_offset, _ = struct.unpack(
      "<HHHHIIH", data[eocd_pos + 4 : eocd_pos + 22]
  )
  pos = cd_offset
  cd_end = cd_offset + cd_size
  entries: dict[str, bytes] = {}
  while pos < cd_end:
    sig = data[pos : pos + 4]
    if sig == b"DE\x01\x02":
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          _,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack("<HHHHIIIIIHHHHHII", data[pos + 4 : pos + 50])
      hdr_len = 50
    elif sig == b"PK\x01\x02":
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          _,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack("<HHHHHHIIIHHHHHII", data[pos + 4 : pos + 46])
      hdr_len = 46
    else:
      break
    fname = data[pos + hdr_len : pos + hdr_len + fn_len].decode(
        "utf-8", errors="replace"
    )
    pos += hdr_len + fn_len + ex_len + cm_len

    lh_sig = data[lh_off : lh_off + 4]
    lh_len = 34 if lh_sig == b"DE\x03\x04" else 30
    l_fn_len, l_ex_len = struct.unpack(
        "<HH", data[lh_off + lh_len - 4 : lh_off + lh_len]
    )
    raw_start = lh_off + lh_len + l_fn_len + l_ex_len
    raw_bytes = data[raw_start : raw_start + csize]
    entries[fname] = raw_bytes if comp == 0 else zlib.decompress(raw_bytes, -15)
  return entries


def summarize_cst_archive(cst_path: str) -> dict[str, Any]:
  """Extracts a complete structural summary from an archived .cst file in memory."""
  entries = read_cst_archive_in_memory(cst_path)
  mh_raw = entries.get("Model/3D/ModelHistory.json", b"{}")
  mh = json.loads(mh_raw.decode("utf-8", errors="replace"))
  hist = mh.get("history", [])

  with_counts = collections.Counter()
  method_counts = collections.Counter()
  for item in hist:
    code_str = "\n".join(item.get("code", []))
    for m in re.finditer(
        r"With\s+([A-Za-z0-9_.]+)(.*?)End With", code_str, re.S
    ):
      with_counts[m.group(1)] += 1
    for line in code_str.splitlines():
      s = line.strip()
      if (
          not s
          or s.startswith("'")
          or s.startswith(".")
          or s.startswith("With ")
          or s.startswith("End With")
      ):
        continue
      m2 = re.search(r"^([A-Za-z0-9_]+\.[A-Za-z0-9_]+)", s)
      if m2:
        method_counts[m2.group(1)] += 1

  params = json.loads(
      entries.get("Model/Parameters.json", b"{}").decode(
          "utf-8", errors="replace"
      )
  )
  sim_props = json.loads(
      entries.get("Model/simulationproperties.json", b"{}").decode(
          "utf-8", errors="replace"
      )
  )
  anchors = json.loads(
      entries.get("Model/3D/anchorpoints.json", b"{}").decode(
          "utf-8", errors="replace"
      )
  )
  return {
      "entry_count": len(entries),
      "history_count": len(hist),
      "parameters": params.get("parameters", []),
      "simulation_properties": sim_props,
      "portpins": anchors.get("portpins", []),
      "with_objects": dict(with_counts.most_common()),
      "standalone_methods": dict(method_counts.most_common()),
      "cby_files": sorted(k for k in entries if k.endswith(".cby")),
  }


def main() -> None:
  parser = argparse.ArgumentParser(
      description="Read-Only In-Memory CST Inspector"
  )
  parser.add_argument("cst_path", help="Path to .cst archive")
  parser.add_argument(
      "--out-json", default=None, help="Optional JSON output path"
  )
  args = parser.parse_args()

  summary = summarize_cst_archive(args.cst_path)
  out_str = json.dumps(summary, indent=2)
  if args.out_json:
    with open(args.out_json, "w", encoding="utf-8") as f:
      f.write(out_str + "\n")
  print(out_str)


if __name__ == "__main__":
  main()
