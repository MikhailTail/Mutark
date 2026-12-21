"""SolidWorks attached-window viewport capture postamble for `/exec` payloads."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,import-outside-toplevel,invalid-name

from typing import Any


def main(cfg: dict[str, Any], host_globals: dict[str, Any]) -> None:
  """Clears CommandInProgress and captures attached SW window PNG if requested."""
  bound = host_globals.get("_gc_bound")
  if (
      int(host_globals.get("_GEMCAD_ATTACHED_PID", 0) or 0) > 0
      and bound is not None
  ):
    try:
      bound.CommandInProgress = False
    except Exception:
      pass

  if not bool(cfg.get("capture_attached_png")):
    return

  png_b64 = None
  try:
    import base64
    import ctypes
    from ctypes import wintypes
    import io
    from PIL import Image

    target_hwnd = int(host_globals.get("SW_HWND") or 0)
    if target_hwnd > 0:
      try:
        doc = host_globals.get("doc")
        if doc is None and bound is not None:
          active_doc = getattr(bound, "ActiveDoc", None)
          doc = active_doc() if callable(active_doc) else active_doc
        if doc is not None and hasattr(doc, "GraphicsRedraw2"):
          doc.GraphicsRedraw2()
      except Exception:
        pass

      class _GcRect(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

      class _GcBmih(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", ctypes.c_long),
            ("biHeight", ctypes.c_long),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", ctypes.c_long),
            ("biYPelsPerMeter", ctypes.c_long),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

      u32 = ctypes.windll.user32
      g32 = ctypes.windll.gdi32
      rc = _GcRect()
      if u32.GetWindowRect(target_hwnd, ctypes.byref(rc)):
        wp = max(1, rc.right - rc.left)
        hp = max(1, rc.bottom - rc.top)
        if wp >= 120 and hp >= 120:
          sc = 1.0
          try:
            dpi = int(u32.GetDpiForWindow(target_hwnd))
            if dpi > 0:
              sc = float(dpi) / 96.0
          except Exception:
            sc = 1.0
          lw = max(1, int(round(wp / sc)))
          lh = max(1, int(round(hp / sc)))
          hdc = u32.GetWindowDC(target_hwnd)
          if hdc:
            try:
              mdc = g32.CreateCompatibleDC(hdc)
              bm = g32.CreateCompatibleBitmap(hdc, lw, lh)
              old = g32.SelectObject(mdc, bm)
              u32.PrintWindow(target_hwnd, mdc, 2)
              bmi = _GcBmih()
              bmi.biSize = ctypes.sizeof(_GcBmih)
              bmi.biWidth = lw
              bmi.biHeight = -lh
              bmi.biPlanes = 1
              bmi.biBitCount = 32
              bmi.biCompression = 0
              buf = ctypes.create_string_buffer(lw * lh * 4)
              g32.GetDIBits(mdc, bm, 0, lh, buf, ctypes.byref(bmi), 0)
              g32.SelectObject(mdc, old)
              g32.DeleteObject(bm)
              g32.DeleteDC(mdc)
            finally:
              u32.ReleaseDC(target_hwnd, hdc)
            im = Image.frombuffer(
                "RGBA", (lw, lh), buf, "raw", "BGRA", 0, 1
            ).convert("RGB")
            bio = io.BytesIO()
            im.save(bio, format="PNG")
            raw_png = bio.getvalue()
            if raw_png:
              png_b64 = base64.b64encode(raw_png).decode("ascii")
  except Exception:
    png_b64 = None

  host_globals["result"] = {
      "__gemcad_wrapped__": True,
      "inner_result": host_globals.get("result", None),
      "attached_png_b64": png_b64,
  }
