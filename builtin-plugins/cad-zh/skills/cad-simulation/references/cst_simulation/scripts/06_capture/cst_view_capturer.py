#!/usr/bin/env python3
"""CST Studio Suite Viewport & Session 1 GUI Capturer (06_capture).

Configures the 3D viewport (`Plot.DrawBox`, `Plot.RestoreView`,
`Plot.ZoomToStructure`) and extracts the rendered 3D viewport bitmap
(`Model/3D/Model.dib`) or captures the interactive Session 1 GUI window.
"""

import os
import struct
from typing import Any


def configure_viewport_and_drawbox(
    prj: Any, show_bounding_box: bool = False
) -> None:
  """Sets bounding box visibility in the 3D viewport (`Plot.DrawBox`)."""
  flag = "True" if show_bounding_box else "False"
  prj.model3d.add_to_history("set viewport drawbox", f'Plot.DrawBox "{flag}"')


def dib_to_bmp_bytes(dib_bytes: bytes) -> bytes:
  """Prepends the 14-byte BITMAPFILEHEADER to a raw CST Model.dib stream."""
  if dib_bytes[:2] == b"BM":
    return dib_bytes
  header_size = struct.unpack("<I", dib_bytes[:4])[0]
  bpp = struct.unpack("<H", dib_bytes[14:16])[0]
  clr_used = struct.unpack("<I", dib_bytes[32:36])[0]
  palette_size = (clr_used if clr_used else (1 << bpp if bpp <= 8 else 0)) * 4
  bf_off_bits = 14 + header_size + palette_size
  bf_size = 14 + len(dib_bytes)
  bmp_header = struct.pack("<2sIHHI", b"BM", bf_size, 0, 0, bf_off_bits)
  return bmp_header + dib_bytes


def extract_project_viewport_bmp(prj_folder: str, output_bmp_path: str) -> str:
  """Extracts `Model/3D/Model.dib` from an unpacked CST project folder as a standard `.bmp`."""
  dib_path = os.path.join(prj_folder, "Model", "3D", "Model.dib")
  with open(dib_path, "rb") as f:
    dib_bytes = f.read()
  bmp_bytes = dib_to_bmp_bytes(dib_bytes)
  with open(output_bmp_path, "wb") as f:
    f.write(bmp_bytes)
  return output_bmp_path


def capture_restore_view_bmp(
    prj: Any, cst_path: str, view_name: str, output_bmp_path: str
) -> str:
  """Switches the 3D viewport camera (`Top`, `Bottom`, `Nearest Iso`) and saves `.bmp`."""
  vba_code = "\n".join([
      "With Plot",
      '    .DrawBox "False"',
      '    .DrawWorkplane "False"',
      f'    .RestoreView "{view_name}"',
      "    .ZoomToStructure",
      "    .Update",
      "End With",
  ])
  prj.model3d.add_to_history(f"set view {view_name}", vba_code)
  prj.save(cst_path, include_results=False)
  prj_folder = os.path.splitext(cst_path)[0]
  return extract_project_viewport_bmp(prj_folder, output_bmp_path)
