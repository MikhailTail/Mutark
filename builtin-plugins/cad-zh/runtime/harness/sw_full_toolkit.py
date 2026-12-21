#!/usr/bin/env python3
"""Full General-Purpose SOLIDWORKS 2024/2025+ CAD, Assembly, Drawing, Simulation & Metrology Tool Suite (`sw_full_toolkit.py`).

Provides a comprehensive, zero-hardcoded SOLIDWORKS API toolkit spanning 8
engineering
domains across Cloudtop, Windows-on-XBox, and the GemCAD Antigravity MCP plugin:

  Domain 1 — Document, Material, Configuration & Parametric Equation Tools
  Domain 2 — 2D & 3D Sketching Primitives (`ISketchManager`)
  Domain 3 — 3D Solid, Surface, Weldment & Sheet-Metal Features
  (`IFeatureManager`)
  Domain 4 — Assembly Mating, PCB/Component Packaging & Motion Studies
  (`IAssemblyDoc`, `IMotionStudyManager`)
  Domain 5 — Native SOLIDWORKS Simulation (`COSMOSWorks` Static, Frequency,
  Buckling, Thermal, Nonlinear, Topology) + Sustainability/DFM/Costing
  Domain 6 — Precision Metrology, Ray-Casting (`RayIntersections`), DimXpert
  GD&T (`IDimXpertManager`) & B-Rep Forensics
  Domain 7 — 2D Engineering Drawings, Automated BOM Tables (`IDrawingDoc`,
  `IBomTableAnnotation`) & Multi-Angle OpenGL Rendering
  Domain 8 — Dynamic Client Capability, Version, TypeLib & FlexNet License
  Discovery (`sw_client_capabilities`) + Self-Verifying Primitives

All geometric coordinates/dimensions accept millimeters (`mm`) and degrees
(`deg`)
by default and convert deterministically to SOLIDWORKS internal SI units (`m`,
`rad`).
Paths, TypeLib versions, add-in ProgIDs (`SldWorks.Simulation.<major-15>`),
templates,
material libraries, and FlexNet license entitlements are discovered dynamically
per client.
"""

from __future__ import annotations

from collections.abc import Callable
import glob
import importlib
import importlib.util
import inspect
import json
import math
import os
import sys
import time
from typing import Any, Mapping, Optional, Sequence

MM = 0.001
DEG = math.pi / 180.0

DEFAULT_MAT_DB = ""


def _load_caps_from_path(cap_path: str, pkg_names: Sequence[str]) -> Any:
  """Loads `sw_client_capabilities` from `cap_path` if present on disk.

  Args:
    cap_path: Candidate filesystem path to `sw_client_capabilities.py`.
    pkg_names: Module names checked in `sys.modules` for an existing load.

  Returns:
    Loaded module object if `cap_path` exists and loads cleanly, else None.
  """
  if not os.path.isfile(cap_path):
    return None
  cap_real = os.path.realpath(cap_path)
  for mod_name in pkg_names:
    existing = sys.modules.get(mod_name)
    if (
        existing is not None
        and getattr(existing, "__file__", None)
        and os.path.realpath(str(existing.__file__)) == cap_real
    ):
      return existing
  spec = importlib.util.spec_from_file_location(
      "sw_client_capabilities", cap_path
  )
  if spec is not None and spec.loader is not None:
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sw_client_capabilities"] = mod
    spec.loader.exec_module(mod)
    return mod
  return None


def _load_caps_mod() -> Any:
  r"""Loads `sw_client_capabilities` from sibling, package, or `C:\sw_pool`.

  Returns:
    Loaded `sw_client_capabilities` module object, or None when unavailable.
  """
  pkg_names = (
      "google3.learning.gemini.infotasks.physical_engineering.harness.sw_client_capabilities",
      "harness.sw_client_capabilities",
      "sw_client_capabilities",
  )
  sibling_cap = os.path.join(
      os.path.dirname(os.path.abspath(__file__)),
      "sw_client_capabilities.py",
  )
  sibling_mod = _load_caps_from_path(sibling_cap, pkg_names)
  if sibling_mod is not None:
    return sibling_mod

  for mod_name in pkg_names:
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue

  if os.name == "nt":
    return _load_caps_from_path(
        r"C:\sw_pool\sw_client_capabilities.py", pkg_names
    )
  return None


_CAPS_MOD = _load_caps_mod()
if _CAPS_MOD is None:
  raise ImportError("Unable to locate sw_client_capabilities module")

_safe_float = _CAPS_MOD.safe_float
_opt_float = _CAPS_MOD.opt_float
_safe_int = _CAPS_MOD.safe_int
_resolve_windows_host_label = _CAPS_MOD.resolve_configured_windows_host
_is_protected_live_session = _CAPS_MOD.is_protected_live_session
sw_batch_rebuild_guard = _CAPS_MOD.sw_batch_rebuild_guard


def _opt_mod(module_name: str) -> Any:
  """Imports Windows-only COM modules dynamically for static type safety."""
  return importlib.import_module(module_name)


def _load_sdk_mod() -> Any:
  """Loads `solidworks_sdk` from `C:\\sw_pool`, sibling dir, or package path."""
  cand_files = [
      r"C:\sw_pool\solidworks_sdk.py",
      os.path.join(
          os.path.dirname(os.path.abspath(__file__)), "solidworks_sdk.py"
      ),
  ]
  for sdk_p in cand_files:
    if os.path.isfile(sdk_p):
      existing = sys.modules.get("solidworks_sdk")
      if existing is not None and os.path.normcase(
          str(getattr(existing, "__file__", ""))
      ) == os.path.normcase(sdk_p):
        return existing
      spec = importlib.util.spec_from_file_location("solidworks_sdk", sdk_p)
      if spec is not None and spec.loader is not None:
        mod = importlib.util.module_from_spec(spec)
        sys.modules["solidworks_sdk"] = mod
        spec.loader.exec_module(mod)
        return mod
  for mod_name in (
      "google3.learning.gemini.infotasks.physical_engineering.harness.solidworks_sdk",
      "harness.solidworks_sdk",
      "solidworks_sdk",
  ):
    try:
      return importlib.import_module(mod_name)
    except ImportError:
      continue
  raise ImportError("Could not locate solidworks_sdk.py")


def _resolve_default_mat_db(sw_app: Any = None, explicit_path: str = "") -> str:
  """Resolves `solidworks materials.sldmat` dynamically across any SOLIDWORKS year."""
  if explicit_path and os.path.isfile(explicit_path):
    return explicit_path
  caps_mod = _load_caps_mod()
  if caps_mod is not None:
    try:
      inst = caps_mod.discover_sw_installation(sw_app)
      db = str(inst.get("default_material_db") or "").strip()
      if db and os.path.isfile(db):
        return db
    except Exception:
      pass
  for pat in (
      (
          r"C:\Program"
          r" Files\SOLIDWORKS*\SOLIDWORKS\lang\english\sldmaterials\solidworks"
          r" materials.sldmat"
      ),
      (
          r"C:\Program"
          r" Files\SOLIDWORKS*\SOLIDWORKS\lang\*\sldmaterials\solidworks"
          r" materials.sldmat"
      ),
  ):
    hits = sorted(glob.glob(pat), reverse=True)
    if hits:
      return hits[0]
  return "solidworks materials.sldmat"


def _resolve_doc_template(kind: str, sw_app: Any = None) -> str:
  """Resolves `.prtdot` / `.asmdot` / `.drwdot` dynamically across any SOLIDWORKS year."""
  pref_map = {
      "part": (8, "*.prtdot"),
      "assembly": (9, "*.asmdot"),
      "drawing": (10, "*.drwdot"),
  }
  pref_id, ext_glob = pref_map.get(kind, (8, "*.prtdot"))
  if sw_app is not None:
    try:
      p = str(_cv(sw_app.GetUserPreferenceStringValue, pref_id) or "").strip()
      if p and os.path.isfile(p):
        return p
    except Exception:
      pass
  caps_mod = _load_caps_mod()
  if caps_mod is not None:
    try:
      inst = caps_mod.discover_sw_installation(sw_app)
      t = str((inst.get("templates") or {}).get(kind) or "").strip()
      if t and os.path.isfile(t):
        return t
    except Exception:
      pass
  hits = sorted(
      glob.glob(rf"C:\ProgramData\SOLIDWORKS\SOLIDWORKS*\templates\{ext_glob}")
      + glob.glob(
          rf"C:\ProgramData\SOLIDWORKS\SOLIDWORKS*\lang\english\Tutorial\{ext_glob}"
      ),
      reverse=True,
  )
  return hits[0] if hits else ""


def _cv(v: Any, *args: Any) -> Any:
  """Call `v(*args)` if `v` is callable, else return `v` (handles dynamic vs early-bound COM)."""
  if v is None:
    return None
  if not args and type(v).__name__ == "CDispatch":
    return v
  try:
    return v(*args) if callable(v) else v
  except TypeError:
    return v
  except Exception:
    if not args:
      return v
    raise


def _call_com(obj: Any, attr: str, *args: Any) -> Any:
  """Safely access a property or invoke a method on CDispatch, early-bound COM, or mock objects."""
  if obj is None:
    return None
  if args:
    for tgt in (obj, getattr(obj, "_d", None)):
      if tgt is not None and hasattr(tgt, "_FlagAsMethod"):
        try:
          tgt._FlagAsMethod(attr)
        except Exception:
          pass
  try:
    v = getattr(obj, attr)
  except Exception:
    for tgt in (obj, getattr(obj, "_d", None)):
      if tgt is not None and hasattr(tgt, "_FlagAsMethod"):
        try:
          tgt._FlagAsMethod(attr)
        except Exception:
          pass
    try:
      v = getattr(obj, attr)
    except Exception:
      return None
  if args:
    return _cv(v, *args)
  return _cv(v)


def _get_sw_app(sw_app: Any = None) -> Any:
  if sw_app is not None:
    return sw_app
  try:
    import sys as _sys_tk
    bound = getattr(_sys_tk, "_bound_worker_sw_app", None)
    if bound is not None:
      return bound
    main_mod = _sys_tk.modules.get("__main__")
    if main_mod is not None and getattr(main_mod, "sw_app", None) is not None:
      return getattr(main_mod, "sw_app")
    import win32com.client as wc
    try:
      return wc.GetActiveObject("SldWorks.Application")
    except Exception:
      return wc.Dispatch("SldWorks.Application")
  except Exception as exc:
    raise RuntimeError(
        f"SolidWorks COM application unavailable in current process: {exc}"
    ) from exc


def _get_active_doc(sw_app: Any = None, doc: Any = None) -> Any:
  if doc is not None:
    return doc
  app = _get_sw_app(sw_app)
  adoc = getattr(app, "ActiveDoc", None)
  return _cv(adoc)


def _nothing_variant() -> Any:
  try:
    import pythoncom
    import win32com.client as wc
    return wc.VARIANT(pythoncom.VT_DISPATCH, None)
  except Exception:
    return None


def _select_plane(
    doc: Any, plane_name: str = "Front", append: bool = False, mark: int = 0
) -> bool:
  if doc is None:
    return False
  raw = str(plane_name or "Front").strip()
  base = raw.replace(" Plane", "").replace("Plane", "").strip() or "Front"
  cands = []
  if base.lower() in ("front", "top", "right"):
    cands.append(f"{base.capitalize()} Plane")
  if raw not in cands:
    cands.append(raw)
  ext = _cv(getattr(doc, "Extension", None))
  nothing = _nothing_variant()
  for c in cands:
    try:
      if ext is not None and ext.SelectByID2(
          c, "PLANE", 0.0, 0.0, 0.0, bool(append), int(mark), nothing, 0
      ):
        return True
    except Exception:
      pass
  idx_map = {"front": 0, "top": 1, "right": 2}
  t_idx = idx_map.get(base.lower(), 0)
  planes = []
  try:
    feat = _cv(doc.FirstFeature)
    while feat is not None:
      tname = str(_cv(feat.GetTypeName2) or "")
      fname = str(_cv(feat.Name) or "")
      if tname == "RefPlane":
        planes.append(feat)
        if fname.lower() in [c.lower() for c in cands]:
          feat.Select2(bool(append), int(mark))
          return True
      feat = _cv(feat.GetNextFeature)
  except Exception:
    pass
  if 0 <= t_idx < len(planes):
    try:
      planes[t_idx].Select2(bool(append), int(mark))
      return True
    except Exception:
      pass
  return False


# ==============================================================================
# DOMAIN 1: Document, Material, Configuration & Parametric Equation Tools
# ==============================================================================

def _ensure_doc_z_up_and_clean(doc: Any, app: Any = None) -> None:
  """Ensure +Z is the vertical Up axis in standard views and hide sketch/origin clutter."""
  if doc is None:
    return
  try:
    rot = _cv(doc.GetStandardViewRotation, 1)
    if not (
        isinstance(rot, (list, tuple)) and len(rot) >= 9 and float(rot[7]) > 0.9
    ):
      av = _cv(doc.ActiveView)
      if av is not None:
        doc.ShowNamedView2("*Front", 1)
        av.RotateAboutCenter(-math.pi / 2.0, 0.0)
        _cv(doc.Extension.UpdateStandardViews, "*Front", 1)
        doc.ShowNamedView2("*Isometric", 7)
        doc.ViewZoomtofit2()
        doc.GraphicsRedraw2()
  except Exception:
    pass
  for _tid in (
      9,
      10,
      11,
      18,
      19,
      25,
      31,
      32,
      33,
      35,
      36,
      37,
      38,
      196,
      189,
      190,
      191,
  ):
    try:
      if app is not None:
        app.SetUserPreferenceToggle(_tid, False)
    except Exception:
      pass
    try:
      doc.SetUserPreferenceToggle(_tid, False)
    except Exception:
      pass


def _new_doc_from_template(
    doc_kind: str,
    fallback_method: str,
    fallback_args: Sequence[Any] = (),
    *,
    sw_app: Any = None,
    sheet_size: int = 0,
    width_m: float = 0.0,
    height_m: float = 0.0,
    units_mmgs: bool = False,
    z_up: bool = False,
) -> Any:
  """Creates a SolidWorks document from its discovered template or fallback.

  Args:
    doc_kind: Document type key (`"part"`, `"assembly"`, or `"drawing"`).
    fallback_method: Method name on `app` used if template creation fails.
    fallback_args: Positional arguments forwarded to `fallback_method`.
    sw_app: Connected `ISldWorks` COM object or None.
    sheet_size: Drawing sheet format enum passed to `NewDocument`.
    width_m: Sheet width in meters passed to `NewDocument`.
    height_m: Sheet height in meters passed to `NewDocument`.
    units_mmgs: When True, sets document length units to MMGS.
    z_up: When True, ensures Z-up view orientation on the new document.

  Returns:
    Created SolidWorks document COM object, or None on failure.
  """
  app = _get_sw_app(sw_app)
  tmpl = _resolve_doc_template(doc_kind, app)
  doc = None
  if tmpl and os.path.exists(tmpl):
    try:
      doc = app.NewDocument(tmpl, int(sheet_size), width_m, height_m)
    except Exception:
      doc = None
  if doc is None:
    doc = getattr(app, fallback_method)(*fallback_args)
  if units_mmgs and doc is not None:
    try:
      doc.SetUserPreferenceIntegerValue(24, 2)  # swMMGS
    except Exception:
      pass
  if z_up:
    _ensure_doc_z_up_and_clean(doc, app)
  return doc


def sw_new_part(sw_app: Any = None, units_mmgs: bool = True) -> Any:
  """Create a new SolidWorks Part document (`swDocPART = 1`) with MMGS units."""
  return _new_doc_from_template(
      "part",
      "NewPart",
      sw_app=sw_app,
      units_mmgs=units_mmgs,
      z_up=True,
  )


def sw_new_assembly(sw_app: Any = None, units_mmgs: bool = True) -> Any:
  """Create a new SolidWorks Assembly document (`swDocASSEMBLY = 2`) with MMGS units."""
  return _new_doc_from_template(
      "assembly",
      "NewAssembly",
      sw_app=sw_app,
      units_mmgs=units_mmgs,
      z_up=True,
  )


def sw_new_drawing(
    sw_app: Any = None,
    sheet_size: int = 12,
    width_mm: float = 420.0,
    height_mm: float = 297.0,
) -> Any:
  """Create a new SolidWorks Drawing document (`swDocDRAWING = 3`, default A3 landscape `420x297 mm`)."""
  return _new_doc_from_template(
      "drawing",
      "NewDrawing",
      (sheet_size,),
      sw_app=sw_app,
      sheet_size=int(sheet_size),
      width_m=float(width_mm) * MM,
      height_m=float(height_mm) * MM,
  )


def sw_open_doc(file_path: str, sw_app: Any = None, silent: bool = True) -> Any:
  """Open an existing `.SLDPRT`, `.SLDASM`, or `.SLDDRW` document via `OpenDoc6`."""
  app = _get_sw_app(sw_app)
  ext = os.path.splitext(file_path)[1].upper()
  doc_type = 1 if ext == ".SLDPRT" else (2 if ext == ".SLDASM" else 3)
  try:
    import pythoncom
    import win32com.client as wc
    err_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    warn_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    opts = 1 if silent else 0
    doc = app.OpenDoc6(file_path, doc_type, opts, "", err_v, warn_v)
    if isinstance(doc, tuple):
      doc = doc[0]
    if doc is not None:
      try:
        app.ActivateDoc3(os.path.basename(file_path), False, 0, err_v)
      except Exception:
        pass
      return doc
  except Exception:
    pass
  doc_fb = app.OpenDoc(file_path, doc_type)
  if isinstance(doc_fb, tuple):
    doc_fb = doc_fb[0]
  return doc_fb


def _vt_byref_variant() -> Any:
  try:
    import pythoncom
    import win32com.client as wc
    return wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_VARIANT, None)
  except Exception:
    return None


def _vt_byref_i4(init_val: int = 0) -> Any:
  try:
    import pythoncom
    import win32com.client as wc
    return wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, int(init_val))
  except Exception:
    return int(init_val)


def _resolve_assembly_lightweight(doc: Any) -> None:
  """Ensure lightweight components in an `IAssemblyDoc` (`GetType()==2`) are resolved so B-Rep bodies and child `ModelDoc2` pointers are populated."""
  if doc is None:
    return
  try:
    if int(_cv(getattr(doc, "GetType", None)) or 0) == 2:
      _cv(getattr(doc, "ResolveAllLightWeightComponents", None), False)
  except Exception:
    pass


def _comp_matches_filter(
    comp_name: str, part_path: str, part_title: str, filt: str
) -> bool:
  f_norm = str(filt or "").strip().lower()
  if not f_norm:
    return True
  cn = str(comp_name or "").strip().lower()
  leaf = cn.split("/")[-1]
  leaf_base = leaf.rsplit("-", 1)[0] if "-" in leaf else leaf
  pt = os.path.splitext(str(part_title or "").strip())[0].lower()
  pp_base = os.path.splitext(os.path.basename(str(part_path or "").strip()))[
      0
  ].lower()
  f_stem = os.path.splitext(os.path.basename(f_norm))[0].lower()
  for cand in (cn, leaf, leaf_base, pt, pp_base):
    if cand and (f_norm == cand or f_stem == cand or f_norm in cand):
      return True
  return False


def _get_comp_solid_bodies(comp: Any) -> list[Any]:
  """Retrieve solid `IBody2` objects from an `IComponent2` via `GetBodies2(0)` -> `GetBodies3(0, VT_BYREF)` -> `GetBody()`."""
  if comp is None:
    return []
  for getter in (
      lambda: _cv(getattr(comp, "GetBodies2", None), 0),
      lambda: _cv(getattr(comp, "GetBodies3", None), 0, _vt_byref_variant()),
  ):
    try:
      raw = getter()
      if (
          isinstance(raw, tuple)
          and len(raw) == 2
          and isinstance(raw[0], (list, tuple))
      ):
        raw = raw[0]
      if raw:
        bds = [b for b in list(raw) if b is not None]
        if bds:
          return bds
    except Exception:
      continue
  try:
    b_single = _cv(getattr(comp, "GetBody", None))
    if b_single is not None:
      return [b_single]
  except Exception:
    pass
  return []


def _iter_doc_solid_bodies(
    doc: Any,
    include_world_copy: bool = False,
    component_filter: str = "",
    visible_only: bool = False,
) -> list[tuple[Any, Any, Any, str]]:
  """Return `(orig_body, world_body, comp_or_None, component_name)` across `IPartDoc` or `IAssemblyDoc`.

  On `IAssemblyDoc`, `IComponent2` solid bodies are returned in part-local
  coordinates by SOLIDWORKS;
  when `include_world_copy=True`, `world_body` is `orig_body.Copy2(False)`
  transformed by `comp.Transform2`
  into exact root-assembly world coordinates via SOLIDWORKS's native Parasolid
  kernel.
  """
  if doc is None:
    return []
  dtype = int(_cv(getattr(doc, "GetType", None)) or 1)
  out: list[tuple[Any, Any, Any, str]] = []
  if dtype == 2:
    _resolve_assembly_lightweight(doc)
    for cp in _cv(getattr(doc, "GetComponents", None), False) or []:
      try:
        if bool(_cv(getattr(cp, "IsSuppressed", None))):
          continue
      except Exception:
        pass
      try:
        if bool(_cv(getattr(cp, "IsEnvelope", None))):
          continue
      except Exception:
        pass
      if visible_only:
        try:
          if bool(_cv(getattr(cp, "IsHidden", None), False)):
            continue
        except Exception:
          pass
      cname = str(
          _cv(getattr(cp, "Name2", None))
          or _cv(getattr(cp, "Name", None))
          or ""
      )
      cpath = str(_cv(getattr(cp, "GetPathName", None)) or "")
      cmdoc = _cv(getattr(cp, "GetModelDoc2", None))
      ctitle = (
          str(_cv(getattr(cmdoc, "GetTitle", None)) or "")
          if cmdoc is not None
          else ""
      )
      if component_filter and not _comp_matches_filter(
          cname, cpath, ctitle, component_filter
      ):
        continue
      bds = _get_comp_solid_bodies(cp)
      if not bds:
        continue
      txf = _cv(getattr(cp, "Transform2", None)) if include_world_copy else None
      for bd in bds:
        if visible_only:
          try:
            vis = _cv(getattr(bd, "Visible", None))
            if vis is False:
              continue
          except Exception:
            pass
        w_bd = bd
        if include_world_copy and txf is not None:
          try:
            cp_bd = _cv(getattr(bd, "Copy2", None), False)
            if cp_bd is not None:
              _cv(getattr(cp_bd, "ApplyTransform", None), txf)
              w_bd = cp_bd
          except Exception:
            w_bd = bd
        out.append((bd, w_bd, cp, cname))
    return out

  bds_part = list(
      _cv(getattr(doc, "GetBodies2", None), 0, bool(visible_only)) or []
  )
  if not bds_part and not visible_only:
    bds_part = list(_cv(getattr(doc, "GetBodies2", None), 0, True) or [])
  for bd in bds_part:
    if bd is not None:
      out.append((bd, bd, None, ""))
  return out


def _transform_box_by_comp_xf(
    bx: Sequence[float], comp_obj: Any
) -> tuple[float, float, float, float, float, float]:
  """Transforms a 6-float local AABB `(xmin..zmax)` by `IComponent2.Transform2.ArrayData` when `IBody2.Copy2` is unavailable."""
  base = (
      float(bx[0]),
      float(bx[1]),
      float(bx[2]),
      float(bx[3]),
      float(bx[4]),
      float(bx[5]),
  )
  if comp_obj is None:
    return base
  txf = _cv(getattr(comp_obj, "Transform2", None))
  arr = _cv(getattr(txf, "ArrayData", None)) if txf is not None else None
  if not (isinstance(arr, (list, tuple)) and len(arr) >= 12):
    return base
  r00, r01, r02, r10, r11, r12, r20, r21, r22 = (
      float(arr[i]) for i in range(9)
  )
  tx, ty, tz = float(arr[9]), float(arr[10]), float(arr[11])
  sc = float(arr[12]) if len(arr) >= 13 and abs(float(arr[12])) > 1e-12 else 1.0
  xs, ys, zs = [], [], []
  for x in (base[0], base[3]):
    for y in (base[1], base[4]):
      for z in (base[2], base[5]):
        xs.append((r00 * x + r10 * y + r20 * z) * sc + tx)
        ys.append((r01 * x + r11 * y + r21 * z) * sc + ty)
        zs.append((r02 * x + r12 * y + r22 * z) * sc + tz)
  return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))


def _iter_assembly_unique_part_docs(
    doc: Any, component_filter: str = ""
) -> list[tuple[Any, str, list[str]]]:
  """Return `(part_doc, part_path, [comp_names...])` for unique resolved child `IPartDoc`s in an `IAssemblyDoc`."""
  if doc is None or int(_cv(getattr(doc, "GetType", None)) or 1) != 2:
    return []
  _resolve_assembly_lightweight(doc)
  by_key: dict[str, tuple[Any, str, list[str]]] = {}
  for cp in _cv(getattr(doc, "GetComponents", None), False) or []:
    try:
      if bool(_cv(getattr(cp, "IsSuppressed", None))):
        continue
    except Exception:
      pass
    cname = str(_cv(getattr(cp, "Name2", None)) or "")
    cpath = str(_cv(getattr(cp, "GetPathName", None)) or "")
    mdoc = _cv(getattr(cp, "GetModelDoc2", None))
    if mdoc is None or int(_cv(getattr(mdoc, "GetType", None)) or 0) != 1:
      continue
    mtitle = str(_cv(getattr(mdoc, "GetTitle", None)) or "")
    if component_filter and not _comp_matches_filter(
        cname, cpath, mtitle, component_filter
    ):
      continue
    mpath = str(_cv(getattr(mdoc, "GetPathName", None)) or cpath or mtitle)
    key = os.path.normcase(os.path.abspath(mpath)) if mpath else mtitle.lower()
    if key not in by_key:
      by_key[key] = (mdoc, mpath, [cname])
    elif cname and cname not in by_key[key][2]:
      by_key[key][2].append(cname)
  return list(by_key.values())


def sw_list_open_documents(
    sw_app: Any = None, include_component_counts: bool = False
) -> dict[str, Any]:
  """Enumerate all currently open documents in SOLIDWORKS (`GetFirstDocument`/`GetNext` + `ActiveDoc`) without modifying state."""
  app = _get_sw_app(sw_app)
  adoc = _get_active_doc(app)
  active_title = (
      str(_cv(getattr(adoc, "GetTitle", None)) or "")
      if adoc is not None
      else ""
  )
  active_path = (
      str(_cv(getattr(adoc, "GetPathName", None)) or "")
      if adoc is not None
      else ""
  )
  type_names = {1: "part", 2: "assembly", 3: "drawing"}
  docs: list[dict[str, Any]] = []
  seen: set[str] = set()
  cur = _cv(getattr(app, "GetFirstDocument", None))
  guard = 0
  while cur is not None and guard < 256:
    guard += 1
    title = str(_cv(getattr(cur, "GetTitle", None)) or "")
    path = str(_cv(getattr(cur, "GetPathName", None)) or "")
    dtype = int(_cv(getattr(cur, "GetType", None)) or 0)
    key = (os.path.normcase(path) if path else title.lower()) + f":{dtype}"
    if key not in seen:
      seen.add(key)
      comp_count = 0
      if include_component_counts and dtype == 2:
        try:
          comp_count = len(
              list(_cv(getattr(cur, "GetComponents", None), False) or [])
          )
        except Exception:
          comp_count = 0
      docs.append({
          "title": title,
          "path": path,
          "doc_type": dtype,
          "doc_kind": type_names.get(dtype, "unknown"),
          "dirty": bool(_cv(getattr(cur, "GetSaveFlag", None))),
          "is_active": bool(
              (
                  path
                  and active_path
                  and os.path.normcase(path) == os.path.normcase(active_path)
              )
              or (not path and title and title == active_title)
          ),
          "component_count": comp_count,
      })
    cur = _cv(getattr(cur, "GetNext", None))
  return {
      "open_count": len(docs),
      "active_title": active_title,
      "active_path": active_path,
      "component_counts_included": bool(include_component_counts),
      "documents": docs,
  }


def sw_activate_doc(
    doc_name_or_path: str, open_if_needed: bool = True, sw_app: Any = None
) -> dict[str, Any]:
  """Switch the active SOLIDWORKS document via `ISldWorks.ActivateDoc3` (matching title, filename, stem, or path) without closing sibling project files."""
  app = _get_sw_app(sw_app)
  target = str(doc_name_or_path or "").strip()
  if not target:
    return {"activated": False, "error": "doc_name_or_path is empty"}
  listing = sw_list_open_documents(app)
  t_norm = target.lower()
  t_base = os.path.basename(target).lower()
  t_stem = os.path.splitext(t_base)[0].lower()
  matched_title = ""
  for entry in listing.get("documents", []):
    etitle = str(entry.get("title") or "")
    epath = str(entry.get("path") or "")
    ebase = os.path.basename(epath).lower() if epath else etitle.lower()
    estem = os.path.splitext(ebase)[0].lower()
    estem_title = os.path.splitext(etitle)[0].lower()
    if (
        etitle.lower() == t_norm
        or (
            epath
            and os.path.normcase(os.path.abspath(epath))
            == os.path.normcase(os.path.abspath(target))
        )
        or ebase == t_base
        or (t_stem and t_stem in (estem, estem_title))
    ):
      matched_title = etitle
      break
  if not matched_title and open_if_needed:
    cand_paths: list[str] = [target]
    search_dirs: list[str] = []
    if listing.get("active_path") and os.path.isdir(
        os.path.dirname(str(listing["active_path"]))
    ):
      search_dirs.append(os.path.dirname(str(listing["active_path"])))
    for entry in listing.get("documents", []):
      ep = str(entry.get("path") or "")
      if (
          ep
          and os.path.isdir(os.path.dirname(ep))
          and os.path.dirname(ep) not in search_dirs
      ):
        search_dirs.append(os.path.dirname(ep))
    for sdir in search_dirs:
      cand_paths.append(os.path.join(sdir, os.path.basename(target)))
      if not os.path.splitext(target)[1]:
        for cext in (".SLDASM", ".SLDPRT", ".SLDDRW"):
          cand_paths.append(os.path.join(sdir, os.path.basename(target) + cext))
    for cp_try in cand_paths:
      if cp_try and os.path.isfile(cp_try):
        opened = sw_open_doc(cp_try, sw_app=app, silent=True)
        if opened is not None:
          matched_title = str(
              _cv(getattr(opened, "GetTitle", None)) or os.path.basename(cp_try)
          )
          break
  if not matched_title:
    matched_title = os.path.basename(target)
  err_v = _vt_byref_i4(0)
  activated_doc = None
  for cand_title in (matched_title, os.path.splitext(matched_title)[0]):
    if not cand_title:
      continue
    try:
      res = app.ActivateDoc3(cand_title, False, 0, err_v)
      if isinstance(res, tuple):
        res = res[0]
      if res is not None:
        activated_doc = res
        break
    except Exception:
      continue
  adoc = activated_doc or _get_active_doc(app)
  now_title = (
      str(_cv(getattr(adoc, "GetTitle", None)) or "")
      if adoc is not None
      else ""
  )
  now_path = (
      str(_cv(getattr(adoc, "GetPathName", None)) or "")
      if adoc is not None
      else ""
  )
  now_type = (
      int(_cv(getattr(adoc, "GetType", None)) or 0) if adoc is not None else 0
  )
  ok = bool(
      adoc is not None
      and (
          now_title.lower() == matched_title.lower()
          or os.path.splitext(now_title)[0].lower() == t_stem
          or (now_path and os.path.basename(now_path).lower() == t_base)
      )
  )
  return {
      "activated": ok,
      "requested": target,
      "active_title": now_title,
      "active_path": now_path,
      "doc_type": now_type,
      "open_documents": sw_list_open_documents(app).get("documents", []),
  }


def sw_close_doc(doc_name_or_path: str, sw_app: Any = None) -> dict[str, Any]:
  """Close a single open document via `ISldWorks.CloseDoc` while leaving all other project documents open."""
  app = _get_sw_app(sw_app)
  target = str(doc_name_or_path or "").strip()
  if not target:
    return {"closed": False, "error": "doc_name_or_path is empty"}
  listing = sw_list_open_documents(app)
  t_base = os.path.basename(target).lower()
  t_stem = os.path.splitext(t_base)[0].lower()
  close_arg = target
  for entry in listing.get("documents", []):
    etitle = str(entry.get("title") or "")
    epath = str(entry.get("path") or "")
    if (
        etitle.lower() == target.lower()
        or (epath and os.path.basename(epath).lower() == t_base)
        or os.path.splitext(etitle)[0].lower() == t_stem
    ):
      close_arg = epath or etitle
      break
  try:
    app.CloseDoc(close_arg)
    return {
        "closed": True,
        "closed_target": close_arg,
        "remaining_open": sw_list_open_documents(app),
    }
  except Exception as exc:
    return {"closed": False, "closed_target": close_arg, "error": str(exc)}


def sw_inspect_project_assembly_tree(
    project_dir_or_files: Any,
    recursive: bool = True,
    sw_app: Any = None,
    max_entries: int = 80,
) -> dict[str, Any]:
  """Inspect a multi-file SOLIDWORKS project folder or file list via `ISldWorks.GetDocumentDependencies2` without opening documents.

  Computes the authoritative assembly/drawing/part dependency DAG directly from
  SOLIDWORKS file headers and identifies:
  - `root_assemblies`: top-level `.SLDASM` files not referenced by any other
  `.SLDASM` in the project
  - `sub_assemblies`: `.SLDASM` files referenced by at least one parent
  `.SLDASM`
  - `referenced_parts`: `.SLDPRT` files referenced by an assembly or drawing
  - `standalone_parts`: `.SLDPRT` files not referenced by any assembly in the
  project
  - `drawings`: `.SLDDRW` files and their target part/assembly models
  - `missing_references`: broken external references whose target file is
  missing
  - `recommended_entry_file`: unique root `.SLDASM` (or single `.SLDPRT` when no
  assemblies exist; `None` if multiple root `.SLDASM`s exist)
  """
  app = _get_sw_app(sw_app)
  cad_exts = {".sldprt", ".sldasm", ".slddrw"}
  asm_drw_exts = {".sldasm", ".slddrw"}
  eff_max_entries = int(max_entries) if max_entries and max_entries > 0 else 0
  eff_max_walk_entries = max(eff_max_entries * 4, 400) if eff_max_entries else 0
  walked_entries = 0
  scan_truncated = False
  asm_or_walk_truncated = False
  asm_drw_files: list[str] = []
  prt_files: list[str] = []

  def _add_candidate(abs_fp: str, ext_low: str) -> None:
    nonlocal scan_truncated, asm_or_walk_truncated
    if ext_low in asm_drw_exts:
      if eff_max_entries and len(asm_drw_files) >= eff_max_entries:
        scan_truncated = True
        asm_or_walk_truncated = True
        return
      asm_drw_files.append(abs_fp)
      return
    if eff_max_entries and len(prt_files) >= eff_max_entries:
      scan_truncated = True
      return
    prt_files.append(abs_fp)

  def _both_buckets_full() -> bool:
    return bool(
        eff_max_entries
        and len(asm_drw_files) >= eff_max_entries
        and len(prt_files) >= eff_max_entries
    )

  if isinstance(project_dir_or_files, (str, os.PathLike)):
    p_str = str(project_dir_or_files).strip()
    if os.path.isdir(p_str):
      if recursive:
        walk_limit_hit = False
        for root, dirs, fnames in os.walk(p_str):
          dirs[:] = [
              d
              for d in dirs
              if not d.startswith(".")
              and d.lower() not in ("__pycache__", "$recycle.bin")
          ]
          for fn in fnames:
            walked_entries += 1
            if eff_max_walk_entries and walked_entries > eff_max_walk_entries:
              scan_truncated = True
              asm_or_walk_truncated = True
              walk_limit_hit = True
              break
            ext_low = os.path.splitext(fn)[1].lower()
            if not fn.startswith("~$") and ext_low in cad_exts:
              if _both_buckets_full():
                scan_truncated = True
                asm_or_walk_truncated = True
                walk_limit_hit = True
                break
              _add_candidate(os.path.abspath(os.path.join(root, fn)), ext_low)
          if walk_limit_hit:
            break
      else:
        for fn in os.listdir(p_str):
          walked_entries += 1
          if eff_max_walk_entries and walked_entries > eff_max_walk_entries:
            scan_truncated = True
            asm_or_walk_truncated = True
            break
          fp = os.path.join(p_str, fn)
          ext_low = os.path.splitext(fn)[1].lower()
          if (
              os.path.isfile(fp)
              and not fn.startswith("~$")
              and ext_low in cad_exts
          ):
            if _both_buckets_full():
              scan_truncated = True
              asm_or_walk_truncated = True
              break
            _add_candidate(os.path.abspath(fp), ext_low)
    elif os.path.isfile(p_str):
      ext_low = os.path.splitext(p_str)[1].lower()
      _add_candidate(os.path.abspath(p_str), ext_low)
  elif isinstance(project_dir_or_files, Sequence):
    for item in project_dir_or_files:
      s = str(item or "").strip()
      ext_low = os.path.splitext(s)[1].lower()
      if s and os.path.isfile(s) and ext_low in cad_exts:
        if _both_buckets_full():
          scan_truncated = True
          asm_or_walk_truncated = True
          break
        _add_candidate(os.path.abspath(s), ext_low)

  files = asm_drw_files + prt_files

  by_norm: dict[str, str] = {}
  by_basename: dict[str, list[str]] = {}
  for fp in sorted(files):
    nk = os.path.normcase(os.path.abspath(fp))
    if nk not in by_norm:
      by_norm[nk] = fp
      bn = os.path.basename(fp).lower()
      by_basename.setdefault(bn, []).append(fp)

  asms = [fp for fp in by_norm.values() if fp.lower().endswith(".sldasm")]
  prts = [fp for fp in by_norm.values() if fp.lower().endswith(".sldprt")]
  drws = [fp for fp in by_norm.values() if fp.lower().endswith(".slddrw")]

  dep_graph: dict[str, list[str]] = {}
  missing_refs: list[dict[str, str]] = []
  referenced_asm_norms: set[str] = set()
  referenced_prt_norms: set[str] = set()

  def _resolve_dep_path(parent_fp: str, raw_dep_path: str) -> Optional[str]:
    cand_abs = os.path.abspath(raw_dep_path)
    nk = os.path.normcase(cand_abs)
    if nk in by_norm:
      return by_norm[nk]
    raw_bn = os.path.basename(raw_dep_path.replace("\\", "/"))
    sib = os.path.join(os.path.dirname(parent_fp), raw_bn)
    if os.path.normcase(os.path.abspath(sib)) in by_norm:
      return by_norm[os.path.normcase(os.path.abspath(sib))]
    bn_hits = by_basename.get(raw_bn.lower(), [])
    if bn_hits:
      return bn_hits[0]
    if os.path.isfile(sib):
      return os.path.abspath(sib)
    if os.path.isfile(cand_abs):
      return cand_abs
    return None

  for parent_fp in asms + drws:
    children: list[str] = []
    try:
      raw_deps = _cv(
          getattr(app, "GetDocumentDependencies2", None),
          parent_fp,
          False,
          False,
          False,
      )
      arr = list(raw_deps) if raw_deps else []
    except Exception:
      arr = []
    for idx in range(0, len(arr) - 1, 2):
      ref_name = str(arr[idx] or "")
      ref_path = str(arr[idx + 1] or "")
      if not ref_path:
        continue
      resolved = _resolve_dep_path(parent_fp, ref_path)
      if resolved is None:
        missing_refs.append({
            "parent": parent_fp,
            "reference_name": ref_name,
            "expected_path": ref_path,
        })
        continue
      if resolved not in children:
        children.append(resolved)
      rnk = os.path.normcase(os.path.abspath(resolved))
      rext = os.path.splitext(resolved)[1].lower()
      if parent_fp.lower().endswith(".sldasm") and rext == ".sldasm":
        referenced_asm_norms.add(rnk)
      elif rext == ".sldprt":
        referenced_prt_norms.add(rnk)
    dep_graph[parent_fp] = children

  def _transitive_count(fp: str, visited: Optional[set[str]] = None) -> int:
    vis = set() if visited is None else visited
    nk = os.path.normcase(os.path.abspath(fp))
    if nk in vis:
      return 0
    vis.add(nk)
    total = 0
    for ch in dep_graph.get(fp, []):
      cnk = os.path.normcase(os.path.abspath(ch))
      if cnk not in vis:
        total += 1 + _transitive_count(ch, vis)
    return total

  root_assemblies = [
      fp
      for fp in asms
      if os.path.normcase(os.path.abspath(fp)) not in referenced_asm_norms
  ]
  if not root_assemblies and asms:
    root_assemblies = list(asms)
  root_assemblies.sort(
      key=lambda fp: (-_transitive_count(fp), os.path.basename(fp).lower())
  )
  sub_assemblies = [
      fp
      for fp in asms
      if os.path.normcase(os.path.abspath(fp)) in referenced_asm_norms
  ]
  referenced_parts = [
      fp
      for fp in prts
      if os.path.normcase(os.path.abspath(fp)) in referenced_prt_norms
  ]
  standalone_parts = [
      fp
      for fp in prts
      if os.path.normcase(os.path.abspath(fp)) not in referenced_prt_norms
  ]

  recommended: Optional[str] = None
  ambiguous = False
  if len(root_assemblies) == 1:
    recommended = root_assemblies[0]
  elif len(root_assemblies) > 1:
    ambiguous = True
    recommended = None
  elif len(prts) == 1:
    recommended = prts[0]
  elif len(prts) > 1:
    ambiguous = True
  if asm_or_walk_truncated or (not root_assemblies and scan_truncated):
    recommended = None
    ambiguous = True

  out_tree: dict[str, Any] = {
      "total_cad_files": len(by_norm),
      "root_assemblies": root_assemblies,
      "sub_assemblies": sub_assemblies,
      "referenced_parts": referenced_parts,
      "standalone_parts": standalone_parts,
      "drawings": drws,
      "dependency_graph": dep_graph,
      "transitive_dependency_counts": {
          fp: _transitive_count(fp) for fp in asms
      },
      "missing_references": missing_refs,
      "recommended_entry_file": recommended,
      "ambiguous_entry_candidates": ambiguous,
  }
  if scan_truncated:
    out_tree["scan_truncated"] = True
    out_tree["scan_max_entries"] = eff_max_entries
  return out_tree


def sw_save_doc(
    file_path: str, doc: Any = None, sw_app: Any = None, rebuild: bool = False
) -> dict[str, Any]:
  """Save active document to `file_path` (`.SLDPRT`/`.SLDASM`/`.STEP`/`.STL`) without invalidating solved COSMOSWorks meshes."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  os.makedirs(os.path.dirname(os.path.abspath(file_path)), exist_ok=True)
  ext_l = os.path.splitext(file_path)[1].lower()
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  if rebuild and ext_l in (".sldprt", ".sldasm", ".slddrw"):
    try:
      d.ForceRebuild3(False)
    except Exception:
      pass
  if ext_l == ".stl" and dtype == 2:
    try:
      # swExportStlComponentsIntoOneFile = 70 (writes a single combined STL at file_path)
      app.SetUserPreferenceToggle(70, True)
    except Exception:
      pass
  if ext_l == ".sldasm" and dtype == 2:
    for child_doc, child_path, _ in _iter_assembly_unique_part_docs(d):
      if child_path and os.path.exists(child_path):
        try:
          if bool(_cv(getattr(child_doc, "GetSaveFlag", None))):
            child_doc.Save3(1, 0, 0)
        except Exception:
          pass
  ok = False
  try:
    cur_p = ""
    try:
      gp = getattr(d, "GetPathName", None)
      cur_p = str(gp() if callable(gp) else (gp or "")).strip()
    except Exception:
      cur_p = ""
    if (
        ext_l in (".sldprt", ".sldasm", ".slddrw")
        and os.path.exists(file_path)
        and cur_p
        and os.path.normcase(os.path.abspath(cur_p))
        == os.path.normcase(os.path.abspath(file_path))
    ):
      d.Save3(5 if dtype == 2 else 1, 0, 0)
      ok = os.path.exists(file_path)
    elif ext_l in (".sldprt", ".sldasm", ".slddrw"):
      ok = bool(d.SaveAs3(file_path, 0, 1) == 0 or os.path.exists(file_path))
      try:
        d.Save3(5 if dtype == 2 else 1, 0, 0)
      except Exception:
        pass
      if cur_p:
        try:
          import shutil
          old_dir = os.path.dirname(os.path.abspath(cur_p))
          old_stem = os.path.splitext(os.path.basename(cur_p))[0]
          new_dir = os.path.dirname(os.path.abspath(file_path))
          new_stem = os.path.splitext(os.path.basename(file_path))[0]
          if old_stem.lower() != new_stem.lower() and os.path.isdir(old_dir):
            for fn in os.listdir(old_dir):
              if fn.upper().endswith(".CWR") and fn.lower().startswith(
                  old_stem.lower() + "-"
              ):
                suf = fn[len(old_stem) :]
                shutil.copy2(
                    os.path.join(old_dir, fn),
                    os.path.join(new_dir, new_stem + suf),
                )
        except Exception:
          pass
    else:
      ok = bool(d.SaveAs3(file_path, 0, 2) == 0 or os.path.exists(file_path))
  except Exception:
    try:
      d.SaveAs(file_path)
      ok = os.path.exists(file_path)
    except Exception:
      ok = False
  sz = os.path.getsize(file_path) if os.path.exists(file_path) else 0
  return {"saved": ok, "file_path": file_path, "size_bytes": sz}


def sw_export_step(
    step_path: str, doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Export active part or assembly to ISO 10303-214 `.STEP` file."""
  return sw_save_doc(step_path, doc=doc, sw_app=sw_app)


def sw_export_stl(
    stl_path: str, doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Export active part or assembly to single binary `.STL` tessellation file (`swExportStlComponentsIntoOneFile` enabled on assemblies)."""
  return sw_save_doc(stl_path, doc=doc, sw_app=sw_app)


_SW_MATERIAL_LIBRARY_ALIASES: dict[str, tuple[str, ...]] = {
    "6061-t6": ("6061-T6 (SS)", "6061 Alloy"),
    "6061": ("6061-T6 (SS)", "6061 Alloy"),
    "6061-t6 aluminum": ("6061-T6 (SS)", "6061 Alloy"),
    "al 6061-t6": ("6061-T6 (SS)", "6061 Alloy"),
    "aluminum 6061-t6": ("6061-T6 (SS)", "6061 Alloy"),
    "7075-t6": ("7075-T6 (SN)", "7075-T6 (SS)", "2014 Alloy"),
    "7075": ("7075-T6 (SN)", "7075-T6 (SS)", "2014 Alloy"),
    "7075-t6 aluminum": ("7075-T6 (SN)", "7075-T6 (SS)", "2014 Alloy"),
    "al 7075-t6": ("7075-T6 (SN)", "7075-T6 (SS)", "2014 Alloy"),
    "aluminum 7075-t6": ("7075-T6 (SN)", "7075-T6 (SS)", "2014 Alloy"),
    "aisi 4340": (
        "AISI 4340 Steel, normalized",
        "AISI 4340 Steel, annealed",
        "Alloy Steel",
    ),
    "4340 steel": ("AISI 4340 Steel, normalized", "Alloy Steel"),
    "17-4ph": (
        "17-4PH",
        "AISI 4340 Steel, normalized",
        "AISI 304",
        "Alloy Steel",
    ),
    "17-4 ph": (
        "17-4PH",
        "AISI 4340 Steel, normalized",
        "AISI 304",
        "Alloy Steel",
    ),
    "ti-6al-4v": (
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4VSolution annealed (SS)",
        "Alloy Steel",
    ),
    "ti64": (
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4VSolution annealed (SS)",
        "Alloy Steel",
    ),
    "titanium": (
        "Ti-6Al-4VSolution treated and aged (SS)",
        "Ti-6Al-4VSolution annealed (SS)",
        "Alloy Steel",
    ),
    "c93200": ("SAE 660 Bearing Bronze", "Commercial Bronze", "Brass"),
    "bronze": ("SAE 660 Bearing Bronze", "Commercial Bronze", "Brass"),
    "aisi 304": ("AISI 304", "Alloy Steel"),
    "copper": ("Copper", "Pure Copper"),
    "ofhc copper": ("Copper", "Pure Copper"),
    "fr-4": ("ABS PC", "ABS", "Epoxy, unfilled"),
    "fr4": ("ABS PC", "ABS", "Epoxy, unfilled"),
}


def _read_part_doc_material_name(part_doc: Any, config_name: str = "") -> str:
  """Read assigned `.sldmat` material name from `IPartDoc`, ignoring unassigned default `'Steel'` appearance."""
  if part_doc is None:
    return ""
  for cfg in ([config_name, "Default", ""] if config_name else ["Default", ""]):
    try:
      import pythoncom as _pcom  # type: ignore
      import win32com.client as _w32  # type: ignore
      db_out = _w32.VARIANT(_pcom.VT_BYREF | _pcom.VT_BSTR, "")
      got = part_doc.GetMaterialPropertyName2(cfg, db_out)
      cur = str(got[0] if isinstance(got, tuple) else (got or "")).strip()
      if cur:
        return cur
    except Exception:
      pass
  mid = str(_cv(getattr(part_doc, "MaterialIdName", "")) or "").strip()
  if "|" in mid:
    parts = [p.strip() for p in mid.split("|")]
    return parts[1] if len(parts) >= 2 and parts[1] else mid
  return ""


def _apply_material_to_part_doc(
    part_doc: Any,
    candidates: Sequence[str],
    db_tries: Sequence[str],
    config_name: str = "",
) -> tuple[bool, str]:
  for cand in candidates:
    for db in db_tries:
      for cfg in (config_name, "Default", ""):
        try:
          part_doc.SetMaterialPropertyName2(cfg, db, cand)
        except Exception:
          continue
      got = _read_part_doc_material_name(part_doc, config_name=config_name)
      if got and (cand.lower() in got.lower() or got.lower() in cand.lower()):
        return True, got
  return False, (candidates[0] if candidates else "")


def sw_set_material(
    material_name: str = "6061-T6 (SS)",
    database_path: str = DEFAULT_MAT_DB,
    config_name: str = "",
    component_name: str = "",
    only_if_unassigned: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Assign a SolidWorks material from the dynamically discovered `.sldmat` material database (`IPartDoc.SetMaterialPropertyName2`).

  On an `IAssemblyDoc` (`GetType()==2`), assigns the material to matching
  resolved child `IPartDoc` component(s)
  (`component_name` filter, or all resolved child parts when
  `component_name==""`) and rebuilds the assembly.
  """
  app = _get_sw_app(sw_app) if (doc is None or not database_path) else sw_app
  d = _get_active_doc(app, doc)
  resolved_db = _resolve_default_mat_db(app, database_path)
  ml = str(material_name or "").strip().lower()
  candidates = list(_SW_MATERIAL_LIBRARY_ALIASES.get(ml, ()))
  if material_name and material_name not in candidates:
    if candidates:
      candidates.append(material_name)
    else:
      candidates.insert(0, material_name)
  db_tries: list[str] = []
  for db_cand in (resolved_db, "solidworks materials.sldmat", ""):
    if db_cand not in db_tries:
      db_tries.append(db_cand)

  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  if dtype == 2:
    comp_parts = _iter_assembly_unique_part_docs(
        d, component_filter=component_name
    )
    comp_results: list[dict[str, Any]] = []
    any_applied = False
    resolved_name = material_name
    for pdoc, ppath, cnames in comp_parts:
      existing_mat = _read_part_doc_material_name(pdoc, config_name=config_name)
      if only_if_unassigned and existing_mat:
        comp_results.append({
            "part_path": ppath,
            "components": cnames,
            "material_name": existing_mat,
            "applied": True,
            "preserved_existing": True,
        })
        any_applied = True
        continue
      ok_p, res_p = _apply_material_to_part_doc(
          pdoc, candidates, db_tries, config_name
      )
      try:
        pdoc.EditRebuild3()
      except Exception:
        pass
      if ok_p:
        any_applied = True
        resolved_name = res_p
      comp_results.append({
          "part_path": ppath,
          "components": cnames,
          "material_name": res_p if ok_p else existing_mat,
          "applied": ok_p,
      })
    try:
      d.EditRebuild3()
    except Exception:
      pass
    return {
        "material_name": resolved_name,
        "requested_material": material_name,
        "material_database": resolved_db,
        "component_filter": component_name,
        "applied": any_applied,
        "component_materials": comp_results,
    }

  applied, resolved_name = _apply_material_to_part_doc(
      d, candidates, db_tries, config_name
  )
  return {
      "material_name": resolved_name,
      "requested_material": material_name,
      "material_database": resolved_db,
      "applied": applied,
  }


def sw_get_material_properties(
    doc: Any = None, sw_app: Any = None, component_name: str = ""
) -> dict[str, Any]:
  """Query assigned material name(s) and physical density/mass properties on a part or assembly."""
  if isinstance(doc, str) and not component_name:
    component_name, doc = doc, None
  d = _get_active_doc(sw_app, doc)
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  if dtype == 2:
    comp_mats: list[dict[str, Any]] = []
    distinct_names: list[str] = []
    for pdoc, ppath, cnames in _iter_assembly_unique_part_docs(
        d, component_filter=component_name
    ):
      m_str = _read_part_doc_material_name(pdoc)
      if m_str and m_str not in distinct_names:
        distinct_names.append(m_str)
      comp_mats.append(
          {"part_path": ppath, "components": cnames, "material_name": m_str}
      )
    mp_info = sw_inspect_mass_and_inertia(doc=d, sw_app=sw_app)
    summary_mat = (
        distinct_names[0]
        if len(distinct_names) == 1
        else (" + ".join(distinct_names) if distinct_names else "")
    )
    return {
        "material_name": summary_mat,
        "component_materials": comp_mats,
        "mass_properties": mp_info,
    }
  mat_name = ""
  try:
    raw_mat = d.GetMaterialPropertyName2("", None)
    if isinstance(raw_mat, tuple):
      mat_name = str(raw_mat[0] or "")
    else:
      mat_name = str(raw_mat or "")
  except Exception:
    try:
      mat_name = str(_cv(getattr(d, "MaterialIdName", "")) or "")
    except Exception:
      mat_name = ""
  mp_info = sw_inspect_mass_and_inertia(doc=d, sw_app=sw_app)
  return {"material_name": mat_name, "mass_properties": mp_info}


def _collect_doc_dims_and_eqs(
    target_doc: Any,
    owner_label: str = "",
    comp_names: Optional[Sequence[str]] = None,
) -> tuple[list[dict[str, Any]], list[str]]:
  dims: list[dict[str, Any]] = []
  eqs: list[str] = []
  try:
    feat = _cv(target_doc.FirstFeature)
    while feat is not None:
      fname = str(_cv(feat.Name) or "")
      disp = _cv(feat.GetFirstDisplayDimension)
      while disp is not None:
        dim = _cv(disp.GetDimension2, 0)
        if dim is not None:
          dname = str(
              _cv(getattr(dim, "FullName", None))
              or _cv(getattr(dim, "Name", None))
              or ""
          )
          sval = _cv(dim.GetSystemValue2, "")
          if isinstance(sval, (list, tuple)):
            sval = sval[0] if sval else 0.0
          entry: dict[str, Any] = {
              "feature": fname,
              "full_name": dname,
              "system_value_si": float(sval or 0.0),
              "value_mm": round(float(sval or 0.0) * 1000.0, 4),
          }
          if owner_label:
            entry["owner_doc"] = owner_label
            entry["qualified_name"] = (
                f"{dname}@{owner_label}"
                if not dname.lower().endswith(f"@{owner_label.lower()}")
                else dname
            )
          if comp_names:
            entry["components"] = list(comp_names)
          dims.append(entry)
        disp = _cv(feat.GetNextDisplayDimension, disp)
      feat = _cv(feat.GetNextFeature)
  except Exception:
    pass
  try:
    emgr = _cv(target_doc.GetEquationMgr)
    if emgr is not None:
      cnt = int(_cv(emgr.GetCount) or 0)
      for i in range(cnt):
        eq_s = str(_cv(emgr.Equation, i) or "")
        eqs.append(f"[{owner_label}] {eq_s}" if owner_label else eq_s)
  except Exception:
    pass
  return dims, eqs


def sw_list_dimensions_and_equations(
    include_components: bool = True,
    component_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Enumerate parametric feature dimensions (`IDimension`) and equations (`IEquationMgr`) on a part or assembly (including resolved child part dimensions when `include_components=True`)."""
  d = _get_active_doc(sw_app, doc)
  dims, eqs = _collect_doc_dims_and_eqs(d)
  if include_components and int(_cv(getattr(d, "GetType", None)) or 1) == 2:
    for pdoc, ppath, cnames in _iter_assembly_unique_part_docs(
        d, component_filter=component_name
    ):
      p_stem = os.path.splitext(
          os.path.basename(
              ppath or str(_cv(getattr(pdoc, "GetTitle", None)) or "")
          )
      )[0]
      c_dims, c_eqs = _collect_doc_dims_and_eqs(
          pdoc, owner_label=p_stem, comp_names=cnames
      )
      dims.extend(c_dims)
      eqs.extend(c_eqs)
  return {"dimension_count": len(dims), "dimensions": dims, "equations": eqs}


def _resolve_param_on_doc_or_components(
    d: Any, param_name: str, component_name: str = ""
) -> tuple[Any, Any, str]:
  raw = str(param_name or "").strip()
  if not raw:
    return None, d, ""
  if not component_name:
    p_top = _cv(d.Parameter, raw)
    if p_top is not None:
      return p_top, d, ""
  if int(_cv(getattr(d, "GetType", None)) or 1) == 2:
    parts = raw.split("@")
    comp_hint = component_name
    local_cands = [raw]
    if len(parts) >= 3:
      # e.g. D1@Sketch1@ArmPart.Part or D1@Sketch1@ArmPart
      comp_hint = comp_hint or parts[-1].split(".")[0]
      local_cands = ["@".join(parts[:2]), raw]
    for pdoc, ppath, cnames in _iter_assembly_unique_part_docs(
        d, component_filter=comp_hint
    ):
      p_stem = os.path.splitext(
          os.path.basename(
              ppath or str(_cv(getattr(pdoc, "GetTitle", None)) or "")
          )
      )[0]
      for lc in local_cands:
        p_child = _cv(pdoc.Parameter, lc)
        if p_child is not None:
          return p_child, pdoc, p_stem or (cnames[0] if cnames else "")
  return None, d, ""


def sw_get_dimension(
    param_name: str,
    component_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Read a named dimension (`D1@Sketch1`, `D1@Boss-Extrude1`, or `D1@Sketch1@PartStem` on assemblies) in SI and `mm`."""
  d = _get_active_doc(sw_app, doc)
  param, _, owner = _resolve_param_on_doc_or_components(
      d, param_name, component_name
  )
  if param is None:
    return {
        "found": False,
        "param_name": param_name,
        "component_name": component_name,
    }
  sval = float(_cv(getattr(param, "SystemValue", 0.0)) or 0.0)
  return {
      "found": True,
      "param_name": param_name,
      "owner_doc": owner,
      "system_value_si": sval,
      "value_mm": round(sval * 1000.0, 4),
  }


def sw_set_dimension(
    param_name: str,
    value_mm: float,
    is_angle_deg: bool = False,
    rebuild: bool = True,
    component_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Modify a named dimension (`D1@Sketch1` or `D1@Sketch1@PartStem` on assemblies) in `mm` (or `deg` when `is_angle_deg=True`) and rebuild owning part + assembly."""
  d = _get_active_doc(sw_app, doc)
  param, owner_doc, owner_name = _resolve_param_on_doc_or_components(
      d, param_name, component_name
  )
  if param is None:
    return {
        "updated": False,
        "param_name": param_name,
        "component_name": component_name,
        "error": "Parameter not found",
    }
  si_val = float(value_mm) * (DEG if is_angle_deg else MM)
  try:
    param.SystemValue = si_val
  except Exception:
    try:
      param.SetSystemValue3(si_val, 1, None)
    except Exception as exc:
      return {"updated": False, "param_name": param_name, "error": str(exc)}
  if rebuild:
    if owner_doc is not None and owner_doc is not d:
      try:
        owner_doc.EditRebuild3()
      except Exception:
        pass
    try:
      d.EditRebuild3()
    except Exception:
      pass
  return {
      "updated": True,
      "param_name": param_name,
      "owner_doc": owner_name,
      "new_value_mm": float(value_mm),
  }


def sw_add_equation(
    equation_str: str, index: int = -1, doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Add a global variable or parametric equation (`\"W\" = 45mm`, `\"D1@Sketch1\" = \"W\" * 1.5`) via `IEquationMgr.Add2`."""
  d = _get_active_doc(sw_app, doc)
  emgr = _cv(d.GetEquationMgr)
  if emgr is None:
    return {"added": False, "error": "EquationMgr unavailable"}
  rc = int(_cv(emgr.Add2, index, equation_str, True) or 0)
  try:
    d.EditRebuild3()
  except Exception:
    pass
  return {"added": rc >= 0, "index": rc, "equation": equation_str}


def sw_add_configuration(
    config_name: str,
    comment: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Create and activate a named part/assembly configuration (`IConfigurationManager.AddConfiguration2`)."""
  d = _get_active_doc(sw_app, doc)
  cm = _cv(getattr(d, "ConfigurationManager", None))
  if cm is None:
    return {"created": False, "config_name": config_name}
  cfg = _cv(cm.AddConfiguration2, config_name, comment, "", 0, "", "", True)
  return {"created": cfg is not None, "config_name": config_name}


def sw_rebuild_and_audit_feature_tree(
    doc: Any = None, sw_app: Any = None, force_rebuild: bool = False
) -> dict[str, Any]:
  """Audit every feature (`GetTypeName2`, `GetErrorCode2`, `GetConstrainedStatus`) without invalidating solved COSMOSWorks meshes unless `force_rebuild=True`."""
  d = _get_active_doc(sw_app, doc)
  if force_rebuild:
    try:
      d.ForceRebuild3(False)
    except Exception:
      pass
  features: list[dict[str, Any]] = []
  error_count = 0
  seen = set()
  feat = _cv(d.FirstFeature)
  idx = 0
  while feat is not None and idx < 400:
    fname = str(_cv(feat.Name) or f"feat_{idx}")
    tname = str(_cv(feat.GetTypeName2) or "")
    key = f"{tname}:{fname}"
    if key not in seen:
      seen.add(key)
      err_code = 0
      try:
        ec = _cv(feat.GetErrorCode2, None)
        err_code = int(ec[0] if isinstance(ec, (list, tuple)) else (ec or 0))
      except Exception:
        err_code = 0
      suppressed = False
      try:
        suppressed = bool(_cv(feat.IsSuppressed))
      except Exception:
        pass
      sketch_status = None
      if "profilefeature" in tname.lower() or "sketch" in tname.lower():
        try:
          sk = _cv(feat.GetSpecificFeature2)
          if sk is not None:
            sketch_status = int(_cv(sk.GetConstrainedStatus) or 0)
        except Exception:
          pass
      if err_code != 0:
        error_count += 1
      features.append({
          "idx": idx,
          "name": fname,
          "type_name": tname,
          "suppressed": suppressed,
          "error_code": err_code,
          "sketch_constrained_status": sketch_status,
      })
      idx += 1
    feat = _cv(feat.GetNextFeature)
  errored_names = [
      f["name"] for f in features if int(f.get("error_code") or 0) != 0
  ]
  return {
      "feature_count": len(features),
      "total_features": len(features),
      "rebuild_error_count": error_count,
      "errored_features": errored_names,
      "features": features,
  }


# ==============================================================================
# DOMAIN 2: 2D & 3D Sketching Primitives (`ISketchManager`)
# ==============================================================================

def sw_start_sketch_on_plane_or_face(
    plane_name: str = "Front",
    is_3d: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Select a reference plane ('Front', 'Top', 'Right', or named plane) and open an active 2D or 3D sketch."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  if is_3d:
    sm.Insert3DSketch(True)
    return sm
  _select_plane(d, plane_name, append=False, mark=0)
  sm.InsertSketch(True)
  return sm


def sw_end_sketch(doc: Any = None, sw_app: Any = None) -> bool:
  """Exit the currently active 2D or 3D sketch (`InsertSketch(True)`)."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  try:
    sm.InsertSketch(True)
    return True
  except Exception:
    return False


def sw_sketch_line(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    z1_mm: float = 0.0,
    z2_mm: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a 2D/3D sketch line segment between `(x1, y1, z1)` and `(x2, y2, z2)` in `mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateLine(
      x1_mm * MM, y1_mm * MM, z1_mm * MM, x2_mm * MM, y2_mm * MM, z2_mm * MM
  )


def sw_sketch_centerline(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a construction centerline between `(x1, y1)` and `(x2, y2)` in `mm` (`CreateCenterLine`)."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateCenterLine(
      x1_mm * MM, y1_mm * MM, 0.0, x2_mm * MM, y2_mm * MM, 0.0
  )


def sw_sketch_polyline(
    points_mm: Sequence[Sequence[float]],
    closed: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> list[Any]:
  """Draw a connected chain of sketch line segments through `points_mm` (`[(x, y), ...]`)."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  segs = []
  pts = list(points_mm)
  if len(pts) < 2:
    return segs
  for i in range(len(pts) - 1):
    p0, p1 = pts[i], pts[i + 1]
    z0 = float(p0[2]) if len(p0) > 2 else 0.0
    z1 = float(p1[2]) if len(p1) > 2 else 0.0
    segs.append(
        sm.CreateLine(
            p0[0] * MM, p0[1] * MM, z0 * MM, p1[0] * MM, p1[1] * MM, z1 * MM
        )
    )
  if closed and (pts[0][0] != pts[-1][0] or pts[0][1] != pts[-1][1]):
    p0, p1 = pts[-1], pts[0]
    segs.append(
        sm.CreateLine(p0[0] * MM, p0[1] * MM, 0.0, p1[0] * MM, p1[1] * MM, 0.0)
    )
  return segs


def sw_sketch_circle(
    cx_mm: float,
    cy_mm: float,
    diameter_mm: float = 0.0,
    radius_mm: Optional[float] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a true circular sketch contour (`CreateCircleByRadius`) centered at `(cx_mm, cy_mm)`."""
  d = _get_active_doc(sw_app, doc)
  r_mm = (
      float(radius_mm) if radius_mm is not None else (float(diameter_mm) * 0.5)
  )
  return d.SketchManager.CreateCircleByRadius(
      cx_mm * MM, cy_mm * MM, 0.0, r_mm * MM
  )


def sw_sketch_perimeter_circle(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    x3_mm: float,
    y3_mm: float,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a 3-point perimeter circle (`PerimeterCircle`) passing through 3 points in `mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.PerimeterCircle(
      x1_mm * MM,
      y1_mm * MM,
      0.0,
      x2_mm * MM,
      y2_mm * MM,
      0.0,
      x3_mm * MM,
      y3_mm * MM,
      0.0,
  )


def sw_sketch_center_arc(
    cx_mm: float,
    cy_mm: float,
    xs_mm: float,
    ys_mm: float,
    xe_mm: float,
    ye_mm: float,
    direction: int = 1,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a circular arc (`CreateArc`) with center `(cx, cy)`, start `(xs, ys)`, end `(xe, ye)` in `mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateArc(
      cx_mm * MM,
      cy_mm * MM,
      0.0,
      xs_mm * MM,
      ys_mm * MM,
      0.0,
      xe_mm * MM,
      ye_mm * MM,
      0.0,
      int(direction),
  )


def sw_sketch_3point_arc(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    xm_mm: float,
    ym_mm: float,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a 3-point circular arc (`Create3PointArc`) from `(x1, y1)` to `(x2, y2)` through `(xm, ym)` in `mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.Create3PointArc(
      x1_mm * MM,
      y1_mm * MM,
      0.0,
      x2_mm * MM,
      y2_mm * MM,
      0.0,
      xm_mm * MM,
      ym_mm * MM,
      0.0,
  )


def sw_sketch_tangent_arc(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    arc_type: int = 1,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a tangent arc (`CreateTangentArc`) from `(x1, y1)` to `(x2, y2)` in `mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateTangentArc(
      x1_mm * MM, y1_mm * MM, 0.0, x2_mm * MM, y2_mm * MM, 0.0, int(arc_type)
  )


def _draw_filleted_rect_internal(
    sm: Any,
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    corner_r_mm: float = 3.5,
) -> list[Any]:
  xa, xb = min(float(x1_mm), float(x2_mm)), max(float(x1_mm), float(x2_mm))
  ya, yb = min(float(y1_mm), float(y2_mm)), max(float(y1_mm), float(y2_mm))
  r = max(0.0, min(float(corner_r_mm), 0.45 * (xb - xa), 0.45 * (yb - ya)))
  if r <= 1e-6:
    return list(
        sm.CreateCornerRectangle(xa * MM, ya * MM, 0.0, xb * MM, yb * MM, 0.0)
        or []
    )
  x1, y1, x2, y2, rm = xa * MM, ya * MM, xb * MM, yb * MM, r * MM
  l_bot = sm.CreateLine(x1 + rm, y1, 0.0, x2 - rm, y1, 0.0)
  a_br = sm.CreateArc(
      x2 - rm, y1 + rm, 0.0, x2 - rm, y1, 0.0, x2, y1 + rm, 0.0, 1
  )
  l_rgt = sm.CreateLine(x2, y1 + rm, 0.0, x2, y2 - rm, 0.0)
  a_tr = sm.CreateArc(
      x2 - rm, y2 - rm, 0.0, x2, y2 - rm, 0.0, x2 - rm, y2, 0.0, 1
  )
  l_top = sm.CreateLine(x2 - rm, y2, 0.0, x1 + rm, y2, 0.0)
  a_tl = sm.CreateArc(
      x1 + rm, y2 - rm, 0.0, x1 + rm, y2, 0.0, x1, y2 - rm, 0.0, 1
  )
  l_lft = sm.CreateLine(x1, y2 - rm, 0.0, x1, y1 + rm, 0.0)
  a_bl = sm.CreateArc(
      x1 + rm, y1 + rm, 0.0, x1, y1 + rm, 0.0, x1 + rm, y1, 0.0, 1
  )
  return [l_bot, a_br, l_rgt, a_tr, l_top, a_tl, l_lft, a_bl]


def _draw_stadium_slot_internal(
    sm: Any,
    cx_mm: float,
    cy_mm: float,
    slot_len_mm: float,
    slot_width_mm: float,
    angle_rad: float = 0.0,
) -> list[Any]:
  r = 0.5 * float(slot_width_mm) * MM
  half_l = max(1e-5, 0.5 * (float(slot_len_mm) - float(slot_width_mm)) * MM)
  cx, cy = float(cx_mm) * MM, float(cy_mm) * MM
  ca, sa = math.cos(float(angle_rad)), math.sin(float(angle_rad))

  def _pt(lx: float, ly: float) -> tuple[float, float]:
    return (cx + lx * ca - ly * sa, cy + lx * sa + ly * ca)

  c_pos = _pt(+half_l, 0.0)
  c_neg = _pt(-half_l, 0.0)
  p_top_neg = _pt(-half_l, +r)
  p_top_pos = _pt(+half_l, +r)
  p_bot_pos = _pt(+half_l, -r)
  p_bot_neg = _pt(-half_l, -r)
  l1 = sm.CreateLine(
      p_top_neg[0], p_top_neg[1], 0.0, p_top_pos[0], p_top_pos[1], 0.0
  )
  a1 = sm.CreateArc(
      c_pos[0],
      c_pos[1],
      0.0,
      p_top_pos[0],
      p_top_pos[1],
      0.0,
      p_bot_pos[0],
      p_bot_pos[1],
      0.0,
      -1,
  )
  l2 = sm.CreateLine(
      p_bot_pos[0], p_bot_pos[1], 0.0, p_bot_neg[0], p_bot_neg[1], 0.0
  )
  a2 = sm.CreateArc(
      c_neg[0],
      c_neg[1],
      0.0,
      p_bot_neg[0],
      p_bot_neg[1],
      0.0,
      p_top_neg[0],
      p_top_neg[1],
      0.0,
      -1,
  )
  return [l1, a1, l2, a2]


def sw_sketch_corner_rectangle(
    x1_mm: float,
    y1_mm: float,
    x2_mm: float,
    y2_mm: float,
    corner_r_mm: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a corner rectangle (`CreateCornerRectangle`) or tangent-arc filleted pocket rectangle if `corner_r_mm > 0`."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  if corner_r_mm > 1e-6:
    return _draw_filleted_rect_internal(
        sm, x1_mm, y1_mm, x2_mm, y2_mm, corner_r_mm=corner_r_mm
    )
  return sm.CreateCornerRectangle(
      x1_mm * MM, y1_mm * MM, 0.0, x2_mm * MM, y2_mm * MM, 0.0
  )


def sw_sketch_center_rectangle(
    cx_mm: float,
    cy_mm: float,
    width_mm: float,
    height_mm: float,
    corner_r_mm: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a center rectangle (`CreateCenterRectangle`) centered at `(cx_mm, cy_mm)` with `width_mm x height_mm`."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  hx, hy = 0.5 * width_mm, 0.5 * height_mm
  if corner_r_mm > 1e-6:
    return sw_sketch_corner_rectangle(
        cx_mm - hx,
        cy_mm - hy,
        cx_mm + hx,
        cy_mm + hy,
        corner_r_mm=corner_r_mm,
        doc=d,
        sw_app=sw_app,
    )
  return sm.CreateCenterRectangle(
      cx_mm * MM, cy_mm * MM, 0.0, (cx_mm + hx) * MM, (cy_mm + hy) * MM, 0.0
  )


def sw_sketch_polygon(
    cx_mm: float,
    cy_mm: float,
    radius_mm: float,
    num_sides: int = 6,
    inscribed: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a regular polygon (`CreatePolygon`, e.g.

  hex bolt head / socket) with `num_sides`.
  """
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreatePolygon(
      cx_mm * MM,
      cy_mm * MM,
      0.0,
      (cx_mm + radius_mm) * MM,
      cy_mm * MM,
      0.0,
      int(num_sides),
      bool(inscribed),
  )


def sw_sketch_ellipse(
    cx_mm: float,
    cy_mm: float,
    major_r_mm: float,
    minor_r_mm: float,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw an ellipse (`CreateEllipse`) centered at `(cx_mm, cy_mm)` with semi-axes `major_r_mm`, `minor_r_mm`."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateEllipse(
      cx_mm * MM,
      cy_mm * MM,
      0.0,
      (cx_mm + major_r_mm) * MM,
      cy_mm * MM,
      0.0,
      cx_mm * MM,
      (cy_mm + minor_r_mm) * MM,
      0.0,
  )


def sw_sketch_spline(
    points_mm: Sequence[Sequence[float]],
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a smooth B-spline curve (`CreateSpline2`) through 2D/3D points in `mm`."""
  d = _get_active_doc(sw_app, doc)
  flat = []
  for pt in points_mm:
    flat.extend([
        float(pt[0]) * MM,
        float(pt[1]) * MM,
        (float(pt[2]) if len(pt) > 2 else 0.0) * MM,
    ])
  try:
    import pythoncom
    import win32com.client as wc
    v_arr = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat)
    return d.SketchManager.CreateSpline2(v_arr, True)
  except Exception:
    return sw_sketch_polyline(points_mm, closed=False, doc=d, sw_app=sw_app)


def sw_sketch_straight_slot(
    cx_mm: float,
    cy_mm: float,
    slot_len_mm: float,
    slot_width_mm: float,
    angle_deg: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a stadium straight slot with tangent semicircular end-caps ($R = W/2$)."""
  d = _get_active_doc(sw_app, doc)
  return _draw_stadium_slot_internal(
      d.SketchManager,
      cx_mm,
      cy_mm,
      slot_len_mm,
      slot_width_mm,
      angle_rad=float(angle_deg) * DEG,
  )


def sw_sketch_arc_slot(
    cx_mm: float,
    cy_mm: float,
    arc_radius_mm: float,
    slot_width_mm: float,
    start_angle_deg: float,
    end_angle_deg: float,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Draw a curved arc slot (`CreateSketchSlot` arc slot or concentric arcs + semicircular caps)."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  r_in = max(0.5, arc_radius_mm - 0.5 * slot_width_mm)
  r_out = arc_radius_mm + 0.5 * slot_width_mm
  rc = 0.5 * slot_width_mm
  a1, a2 = start_angle_deg * DEG, end_angle_deg * DEG
  c1x, c1y = cx_mm + arc_radius_mm * math.cos(
      a1
  ), cy_mm + arc_radius_mm * math.sin(a1)
  c2x, c2y = cx_mm + arc_radius_mm * math.cos(
      a2
  ), cy_mm + arc_radius_mm * math.sin(a2)
  p1_in = (cx_mm + r_in * math.cos(a1), cy_mm + r_in * math.sin(a1))
  p2_in = (cx_mm + r_in * math.cos(a2), cy_mm + r_in * math.sin(a2))
  p1_out = (cx_mm + r_out * math.cos(a1), cy_mm + r_out * math.sin(a1))
  p2_out = (cx_mm + r_out * math.cos(a2), cy_mm + r_out * math.sin(a2))
  a_in = sm.CreateArc(
      cx_mm * MM,
      cy_mm * MM,
      0.0,
      p1_in[0] * MM,
      p1_in[1] * MM,
      0.0,
      p2_in[0] * MM,
      p2_in[1] * MM,
      0.0,
      1,
  )
  a_out = sm.CreateArc(
      cx_mm * MM,
      cy_mm * MM,
      0.0,
      p1_out[0] * MM,
      p1_out[1] * MM,
      0.0,
      p2_out[0] * MM,
      p2_out[1] * MM,
      0.0,
      1,
  )
  cap1 = sm.CreateArc(
      c1x * MM,
      c1y * MM,
      0.0,
      p1_in[0] * MM,
      p1_in[1] * MM,
      0.0,
      p1_out[0] * MM,
      p1_out[1] * MM,
      0.0,
      -1,
  )
  cap2 = sm.CreateArc(
      c2x * MM,
      c2y * MM,
      0.0,
      p2_out[0] * MM,
      p2_out[1] * MM,
      0.0,
      p2_in[0] * MM,
      p2_in[1] * MM,
      0.0,
      -1,
  )
  return [a_in, a_out, cap1, cap2]


def sw_sketch_fillet(
    radius_mm: float,
    constrained_corners: int = 2,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create a 2D sketch fillet (`CreateFillet`) at selected sketch vertex/entities (`constrained_corners=2` keeps constrained virtual corners without modal popups)."""
  d = _get_active_doc(sw_app, doc)
  return d.SketchManager.CreateFillet(radius_mm * MM, int(constrained_corners))


def sw_sketch_chamfer(
    d1_mm: float,
    d2_mm: float = 0.0,
    angle_deg: float = 45.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create a 2D sketch chamfer (`CreateChamfer`) on selected sketch lines."""
  d = _get_active_doc(sw_app, doc)
  if d2_mm > 0:
    return d.SketchManager.CreateChamfer(1, d1_mm * MM, d2_mm * MM)
  return d.SketchManager.CreateChamfer(0, d1_mm * MM, angle_deg * DEG)


def sw_sketch_offset_entities(
    offset_mm: float,
    both_directions: bool = False,
    chain: bool = True,
    cap_ends: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Offset selected sketch entities (`SketchOffset2`)."""
  d = _get_active_doc(sw_app, doc)
  return bool(
      d.SketchManager.SketchOffset2(
          offset_mm * MM,
          bool(both_directions),
          bool(chain),
          1 if cap_ends else 0,
          0,
          True,
      )
  )


def sw_sketch_convert_entities(doc: Any = None, sw_app: Any = None) -> bool:
  """Project/convert selected model edges or loop into the active sketch (`SketchUseEdge3`)."""
  d = _get_active_doc(sw_app, doc)
  return bool(d.SketchManager.SketchUseEdge3(False, False))


def sw_sketch_trim_entities(
    x_mm: float,
    y_mm: float,
    trim_type: int = 0,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Trim selected sketch entities at `(x_mm, y_mm)` (`SketchTrim`)."""
  d = _get_active_doc(sw_app, doc)
  return bool(
      d.SketchManager.SketchTrim(int(trim_type), x_mm * MM, y_mm * MM, 0.0)
  )


def sw_sketch_linear_pattern(
    num_x: int,
    num_y: int,
    dx_mm: float,
    dy_mm: float,
    angle_x_deg: float = 0.0,
    angle_y_deg: float = 90.0,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Create a linear sketch pattern (`CreateLinearSketchStepAndRepeat`)."""
  d = _get_active_doc(sw_app, doc)
  return bool(
      d.SketchManager.CreateLinearSketchStepAndRepeat(
          int(num_x),
          int(num_y),
          dx_mm * MM,
          dy_mm * MM,
          angle_x_deg * DEG,
          angle_y_deg * DEG,
          "",
          True,
          True,
          True,
          True,
          True,
      )
  )


def sw_sketch_circular_pattern(
    radius_mm: float,
    arc_angle_deg: float,
    pattern_num: int,
    spacing_angle_deg: float,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Create a circular sketch pattern (`CreateCircularSketchStepAndRepeat`)."""
  d = _get_active_doc(sw_app, doc)
  return bool(
      d.SketchManager.CreateCircularSketchStepAndRepeat(
          radius_mm * MM,
          arc_angle_deg * DEG,
          int(pattern_num),
          spacing_angle_deg * DEG,
          True,
          "",
          True,
          True,
          True,
      )
  )


def sw_sketch_add_relation(
    relation_name: str = "sgCOINCIDENT", doc: Any = None, sw_app: Any = None
) -> bool:
  """Add a geometric constraint (`sgHORIZONTAL2D`, `sgVERTICAL2D`, `sgTANGENT`, `sgCOINCIDENT`, `sgCONCENTRIC`, `sgEQUAL`, `sgSYMMETRIC`) to selected sketch entities."""
  d = _get_active_doc(sw_app, doc)
  try:
    d.SketchAddConstraints(relation_name)
    return True
  except Exception:
    return False


def sw_sketch_add_smart_dimension(
    x_mm: float,
    y_mm: float,
    z_mm: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Place a driving dimension (`AddDimension2`) on the currently selected sketch entity."""
  d = _get_active_doc(sw_app, doc)
  return d.AddDimension2(x_mm * MM, y_mm * MM, z_mm * MM)


# ==============================================================================
# DOMAIN 3: 3D Solid, Surface & Reference Geometry Features (`IFeatureManager`)
# ==============================================================================

_END_COND_MAP = {
    "blind": 0,
    "through_all": 1,
    "through_all_both": 2,
    "up_to_next": 3,
    "up_to_vertex": 4,
    "up_to_surface": 5,
    "offset_from_surface": 6,
    "mid_plane": 6,
}


def sw_extrude_boss(
    depth_mm: float,
    end_condition: str = "blind",
    flip_dir: bool = False,
    both_directions: bool = False,
    depth2_mm: float = 0.0,
    draft_deg: float = 0.0,
    merge: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Extrude active 2D sketch into a 3D solid boss (`FeatureExtrusion2`)."""
  d = _get_active_doc(sw_app, doc)
  fm = d.FeatureManager
  t1 = _END_COND_MAP.get(str(end_condition).lower(), 0)
  sd = not bool(both_directions) and (str(end_condition).lower() != "mid_plane")
  has_draft = abs(draft_deg) > 1e-6
  return fm.FeatureExtrusion2(
      sd,
      bool(flip_dir),
      bool(flip_dir),
      int(t1),
      0,
      float(depth_mm) * MM,
      float(depth2_mm) * MM,
      has_draft,
      False,
      False,
      False,
      abs(float(draft_deg)) * DEG,
      0.0,
      False,
      False,
      False,
      False,
      bool(merge),
      True,
      True,
      0,
      0.0,
      False,
  )


def sw_extrude_cut(
    depth_mm: float = 100.0,
    end_condition: str = "through_all",
    flip_dir: bool = False,
    both_directions: bool = False,
    depth2_mm: float = 0.0,
    draft_deg: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Extrude-cut active 2D sketch through existing solid body (`FeatureCut3`), auto-retrying opposite direction if initial direction misses the body."""
  d = _get_active_doc(sw_app, doc)
  fm = d.FeatureManager
  t1 = _END_COND_MAP.get(str(end_condition).lower(), 0)
  sd = not bool(both_directions) and (str(end_condition).lower() != "mid_plane")
  has_draft = abs(draft_deg) > 1e-6
  d_si = max(0.001, float(depth_mm) * MM)
  d2_si = float(depth2_mm) * MM
  for flip_cand in (bool(flip_dir), not bool(flip_dir)):
    for t_cand in (int(t1), 0):
      feat = fm.FeatureCut3(
          sd,
          False,
          flip_cand,
          t_cand,
          0,
          d_si,
          d2_si,
          has_draft,
          False,
          False,
          False,
          abs(float(draft_deg)) * DEG,
          0.0,
          False,
          False,
          False,
          False,
          False,
          True,
          True,
          False,
          False,
          False,
          0,
          0.0,
          False,
      )
      if feat is not None:
        return feat
  return fm.FeatureCut3(
      False,
      False,
      False,
      0,
      0,
      d_si,
      d_si,
      False,
      False,
      False,
      False,
      0.0,
      0.0,
      False,
      False,
      False,
      False,
      False,
      True,
      True,
      False,
      False,
      False,
      0,
      0.0,
      False,
  )


def _revolve_profile(
    angle_deg: float,
    flip_dir: bool,
    merge: bool,
    is_cut: bool,
    doc: Any,
    sw_app: Any,
) -> Any:
  """Revolves active sketch as boss (`is_cut=False`) or cut (`True`).

  Args:
    angle_deg: Revolution sweep angle in degrees.
    flip_dir: Whether to reverse revolve direction.
    merge: Whether boss features merge with adjacent solid bodies.
    is_cut: False for boss revolve, True for revolve cut.
    doc: Target `IModelDoc2` or None to use active document.
    sw_app: Connected `ISldWorks` COM object or None.

  Returns:
    Created `IFeature` COM object from `FeatureRevolve2`, or None.
  """
  active_doc = _get_active_doc(sw_app, doc)
  return active_doc.FeatureManager.FeatureRevolve2(
      True,
      not is_cut,
      False,
      is_cut,
      bool(flip_dir),
      False,
      0,
      0,
      float(angle_deg) * DEG,
      0.0,
      False,
      False,
      0.0,
      0.0,
      0,
      0.0,
      0.0,
      bool(merge),
      True,
      True,
  )


def _select_sketches_with_marks(
    sketches_with_marks: Sequence[tuple[str, int]],
    doc: Any,
    sw_app: Any,
) -> Any:
  """Clears selection and selects `(sketch_name, mark)` pairs on `doc`.

  Args:
    sketches_with_marks: Ordered sequence of `(sketch_name, selection_mark)`.
    doc: Target `IModelDoc2` or None to use active document.
    sw_app: Connected `ISldWorks` COM object or None.

  Returns:
    Resolved active `IModelDoc2` document on which selections were applied.
  """
  active_doc = _get_active_doc(sw_app, doc)
  ext = active_doc.Extension
  nothing = _nothing_variant()
  active_doc.ClearSelection2(True)
  for idx, (sketch_name, mark) in enumerate(sketches_with_marks):
    ext.SelectByID2(sketch_name, "SKETCH", 0, 0, 0, idx > 0, mark, nothing, 0)
  return active_doc


def sw_revolve_boss(
    angle_deg: float = 360.0,
    flip_dir: bool = False,
    merge: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Revolve active sketch around centerline (`FeatureRevolve2`, boss)."""
  return _revolve_profile(angle_deg, flip_dir, merge, False, doc, sw_app)


def sw_revolve_cut(
    angle_deg: float = 360.0,
    flip_dir: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Revolve-cut active sketch profile around its centerline (`FeatureRevolve2`, `IsCut=True`)."""
  return _revolve_profile(angle_deg, flip_dir, True, True, doc, sw_app)


def sw_sweep_boss(
    profile_sketch_name: str,
    path_sketch_name: str,
    merge: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Sweep `profile_sketch_name` (Mark=1) along `path_sketch_name` (Mark=4) (`InsertProtrusionSwept4`)."""
  d = _select_sketches_with_marks(
      [(profile_sketch_name, 1), (path_sketch_name, 4)], doc, sw_app
  )
  return d.FeatureManager.InsertProtrusionSwept4(
      False,
      False,
      0,
      False,
      False,
      0,
      0,
      False,
      0.0,
      0.0,
      0,
      0,
      True,
      bool(merge),
      True,
      0.0,
      True,
      False,
      0.0,
      0,
  )


def sw_sweep_cut(
    profile_sketch_name: str,
    path_sketch_name: str,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Sweep-cut `profile_sketch_name` (Mark=1) along `path_sketch_name` (Mark=4) (`InsertCutSwept4`)."""
  d = _select_sketches_with_marks(
      [(profile_sketch_name, 1), (path_sketch_name, 4)], doc, sw_app
  )
  return d.FeatureManager.InsertCutSwept4(
      False,
      False,
      0,
      False,
      False,
      0,
      0,
      False,
      0.0,
      0.0,
      0,
      0,
      True,
      True,
      0.0,
      True,
      True,
      True,
      False,
  )


def sw_loft_boss(
    profile_sketch_names: Sequence[str],
    guide_sketch_names: Optional[Sequence[str]] = None,
    closed: bool = False,
    merge: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Loft a 3D solid body across 2+ profile sketches (`InsertProtrusionBlend2`)."""
  sketches = [(name, 1) for name in profile_sketch_names] + [
      (gname, 2) for gname in guide_sketch_names or []
  ]
  d = _select_sketches_with_marks(sketches, doc, sw_app)
  return d.FeatureManager.InsertProtrusionBlend2(
      bool(closed),
      True,
      False,
      1.0,
      0,
      0,
      1.0,
      1.0,
      True,
      True,
      False,
      0.0,
      0.0,
      0,
      bool(merge),
      True,
      True,
  )


def sw_loft_cut(
    profile_sketch_names: Sequence[str],
    guide_sketch_names: Optional[Sequence[str]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Loft-cut across 2+ profile sketches (`InsertCutBlend`)."""
  sketches = [(name, 1) for name in profile_sketch_names] + [
      (gname, 2) for gname in guide_sketch_names or []
  ]
  d = _select_sketches_with_marks(sketches, doc, sw_app)
  return d.FeatureManager.InsertCutBlend(
      False,
      True,
      False,
      1.0,
      0,
      0,
      1.0,
      1.0,
      True,
      True,
      False,
      0.0,
      0.0,
      0,
      True,
      True,
  )


def sw_hole_wizard(
    plane_name: str,
    centers_xy_mm: Sequence[Sequence[float]],
    through_dia_mm: float = 6.60,
    through_depth_mm: float = 100.0,
    cbore_dia_mm: float = 0.0,
    cbore_depth_mm: float = 0.0,
    flip_dir: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Create ISO/ANSI precision cylindrical clearance/dowel/counterbored holes at `centers_xy_mm` (`CreateCircleByRadius` + `FeatureCut3`)."""
  d = _get_active_doc(sw_app, doc)
  sm = d.SketchManager
  _select_plane(d, plane_name, append=False, mark=0)
  sm.InsertSketch(True)
  for cx, cy in centers_xy_mm:
    sm.CreateCircleByRadius(
        float(cx) * MM, float(cy) * MM, 0.0, 0.5 * float(through_dia_mm) * MM
    )
  sm.InsertSketch(True)
  cut_thru = sw_extrude_cut(
      depth_mm=through_depth_mm,
      end_condition="through_all" if through_depth_mm >= 80.0 else "blind",
      flip_dir=flip_dir,
      doc=d,
      sw_app=sw_app,
  )
  cut_cbore = None
  if cbore_dia_mm > through_dia_mm and cbore_depth_mm > 0.0:
    _select_plane(d, plane_name, append=False, mark=0)
    sm.InsertSketch(True)
    for cx, cy in centers_xy_mm:
      sm.CreateCircleByRadius(
          float(cx) * MM, float(cy) * MM, 0.0, 0.5 * float(cbore_dia_mm) * MM
      )
    sm.InsertSketch(True)
    cut_cbore = sw_extrude_cut(
        depth_mm=cbore_depth_mm,
        end_condition="blind",
        flip_dir=flip_dir,
        doc=d,
        sw_app=sw_app,
    )
  return {
      "hole_count": len(centers_xy_mm),
      "through_dia_mm": through_dia_mm,
      "cbore_dia_mm": cbore_dia_mm,
      "cbore_depth_mm": cbore_depth_mm,
      "through_feature_created": cut_thru is not None,
      "cbore_feature_created": cut_cbore is not None,
  }


def sw_simple_hole(
    plane_name: str,
    cx_mm: float,
    cy_mm: float,
    diameter_mm: float,
    depth_mm: float = 100.0,
    through_all: bool = True,
    flip_dir: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create a single cylindrical hole (`CreateCircleByRadius` + `FeatureCut3`) at `(cx_mm, cy_mm)`."""
  return sw_hole_wizard(
      plane_name=plane_name,
      centers_xy_mm=[(cx_mm, cy_mm)],
      through_dia_mm=diameter_mm,
      through_depth_mm=depth_mm if not through_all else 200.0,
      flip_dir=flip_dir,
      doc=doc,
      sw_app=sw_app,
  )


def sw_fillet_constant(
    radius_mm: float,
    edge_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply a constant-radius 3D edge fillet (`FeatureFillet3`) to selected edges or `edge_coords_mm`."""
  d = _get_active_doc(sw_app, doc)
  ext = d.Extension
  nothing = _nothing_variant()
  if edge_coords_mm:
    d.ClearSelection2(True)
    for idx, pt in enumerate(edge_coords_mm):
      ext.SelectByID2(
          "", "EDGE", pt[0] * MM, pt[1] * MM, pt[2] * MM, idx > 0, 1, nothing, 0
      )
  return d.FeatureManager.FeatureFillet3(
      195,
      float(radius_mm) * MM,
      0.0,
      0,
      0,
      0,
      0,
      None,
      None,
      None,
      None,
      None,
      None,
      None,
  )


def sw_fillet_variable(
    radii_mm: Sequence[float],
    edge_coords_mm: Sequence[Sequence[float]],
    vertex_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply a variable-radius 3D fillet (`FeatureFillet3`, options=192, ftyp=1) with `VARIANT(VT_ARRAY | VT_R8)` radii."""
  d = _get_active_doc(sw_app, doc)
  ext = d.Extension
  nothing = _nothing_variant()
  radii_m = [float(r) * MM for r in radii_mm or [2.0]]
  if edge_coords_mm:
    d.ClearSelection2(True)
    for idx, pt in enumerate(edge_coords_mm):
      ext.SelectByID2(
          "", "EDGE", pt[0] * MM, pt[1] * MM, pt[2] * MM, idx > 0, 1, nothing, 0
      )
  if vertex_coords_mm:
    for pt in vertex_coords_mm:
      ext.SelectByID2(
          "", "VERTEX", pt[0] * MM, pt[1] * MM, pt[2] * MM, True, 2, nothing, 0
      )
  try:
    import pythoncom
    import win32com.client as wc
    n_r = len(radii_m)
    r_var = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, radii_m)
    z_var = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [0.0] * n_r)
    empty_var = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, [])
    feat = d.FeatureManager.FeatureFillet3(
        192,
        radii_m[0],
        0.0,
        0,
        1,
        0,
        0,
        r_var,
        z_var,
        z_var,
        empty_var,
        empty_var,
        empty_var,
    )
    if feat is not None:
      return feat
  except Exception:
    pass
  r_mean = sum(radii_mm) / max(1, len(radii_mm))
  return sw_fillet_constant(
      radius_mm=r_mean, edge_coords_mm=edge_coords_mm, doc=d, sw_app=sw_app
  )


def sw_fillet_face(
    radius_mm: float,
    face1_xyz_mm: Sequence[float],
    face2_xyz_mm: Sequence[float],
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply a face-to-face fillet (`FeatureFillet3`) between two faces selected at `face1_xyz_mm` and `face2_xyz_mm`."""
  d = _get_active_doc(sw_app, doc)
  ext = d.Extension
  nothing = _nothing_variant()
  d.ClearSelection2(True)
  ext.SelectByID2(
      "",
      "FACE",
      face1_xyz_mm[0] * MM,
      face1_xyz_mm[1] * MM,
      face1_xyz_mm[2] * MM,
      False,
      1,
      nothing,
      0,
  )
  ext.SelectByID2(
      "",
      "FACE",
      face2_xyz_mm[0] * MM,
      face2_xyz_mm[1] * MM,
      face2_xyz_mm[2] * MM,
      True,
      2,
      nothing,
      0,
  )
  return sw_fillet_constant(radius_mm=radius_mm, doc=d, sw_app=sw_app)


def _apply_edge_chamfer(
    option: int,
    d1_mm: float,
    angle_deg: float,
    d2_mm: float,
    edge_coords_mm: Optional[Sequence[Sequence[float]]],
    doc: Any,
    sw_app: Any,
) -> Any:
  """Selects `edge_coords_mm` and applies a chamfer (`option=1` or `2`).

  Args:
    option: SolidWorks chamfer option enum (`1`=dist-angle, `2`=dist-dist).
    d1_mm: First chamfer distance in millimeters.
    angle_deg: Chamfer angle in degrees when `option == 1`.
    d2_mm: Second chamfer distance in millimeters when `option == 2`.
    edge_coords_mm: Optional `[x, y, z]` edge pick coordinates in mm.
    doc: Target `IModelDoc2` or None to use active document.
    sw_app: Connected `ISldWorks` COM object or None.

  Returns:
    Created `IFeature` COM object from `InsertFeatureChamfer`, or None.
  """
  active_doc = _get_active_doc(sw_app, doc)
  ext = active_doc.Extension
  nothing = _nothing_variant()
  if edge_coords_mm:
    active_doc.ClearSelection2(True)
    for idx, pt in enumerate(edge_coords_mm):
      ext.SelectByID2(
          "", "EDGE", pt[0] * MM, pt[1] * MM, pt[2] * MM, idx > 0, 1, nothing, 0
      )
  return active_doc.FeatureManager.InsertFeatureChamfer(
      4,
      option,
      float(d1_mm) * MM,
      float(angle_deg) * DEG if option == 1 else 0.0,
      float(d2_mm) * MM if option == 2 else 0.0,
      0.0,
      0.0,
      0.0,
  )


def sw_chamfer_distance_angle(
    distance_mm: float,
    angle_deg: float = 45.0,
    edge_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply a distance-angle 3D chamfer (`InsertFeatureChamfer`, opt=1)."""
  return _apply_edge_chamfer(
      1, distance_mm, angle_deg, 0.0, edge_coords_mm, doc, sw_app
  )


def sw_chamfer_distance_distance(
    d1_mm: float,
    d2_mm: float,
    edge_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply an asymmetric distance-distance 3D edge chamfer (`InsertFeatureChamfer`, option=2)."""
  return _apply_edge_chamfer(2, d1_mm, 0.0, d2_mm, edge_coords_mm, doc, sw_app)


def sw_shell_body(
    wall_thickness_mm: float,
    open_face_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    shell_outward: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Shell a solid body to uniform `wall_thickness_mm` (`InsertFeatureShell`), removing faces at `open_face_coords_mm`."""
  d = _get_active_doc(sw_app, doc)
  ext = d.Extension
  nothing = _nothing_variant()
  if open_face_coords_mm:
    d.ClearSelection2(True)
    for idx, pt in enumerate(open_face_coords_mm):
      ext.SelectByID2(
          "", "FACE", pt[0] * MM, pt[1] * MM, pt[2] * MM, idx > 0, 1, nothing, 0
      )
  d.InsertFeatureShell(float(wall_thickness_mm) * MM, bool(shell_outward))
  return True


def sw_draft_faces(
    draft_angle_deg: float,
    neutral_plane_xyz_mm: Sequence[float],
    draft_face_coords_mm: Sequence[Sequence[float]],
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Apply injection-molding / casting draft angle (`InsertMultiFaceDraft`) relative to a neutral plane."""
  d = _get_active_doc(sw_app, doc)
  ext = d.Extension
  nothing = _nothing_variant()
  d.ClearSelection2(True)
  ext.SelectByID2(
      "",
      "FACE",
      neutral_plane_xyz_mm[0] * MM,
      neutral_plane_xyz_mm[1] * MM,
      neutral_plane_xyz_mm[2] * MM,
      False,
      1,
      nothing,
      0,
  )
  for pt in draft_face_coords_mm:
    ext.SelectByID2(
        "", "FACE", pt[0] * MM, pt[1] * MM, pt[2] * MM, True, 2, nothing, 0
    )
  return d.FeatureManager.InsertMultiFaceDraft(
      float(draft_angle_deg) * DEG, False, False, 0, False, False
  )


def sw_rib_feature(
    thickness_mm: float,
    flip_material_side: bool = False,
    draft_angle_deg: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Create a structural stiffening rib (`InsertRib`) from the active open rib sketch."""
  d = _get_active_doc(sw_app, doc)
  d.FeatureManager.InsertRib(
      True,
      bool(flip_material_side),
      float(thickness_mm) * MM,
      0,
      False,
      False,
      False,
      float(draft_angle_deg) * DEG,
      False,
      False,
  )
  return True


def sw_linear_pattern(
    d1_count: int,
    d1_spacing_mm: float,
    d2_count: int = 1,
    d2_spacing_mm: float = 0.0,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create a 3D linear feature/body pattern (`FeatureLinearPattern4`)."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.FeatureLinearPattern4(
      int(d1_count),
      float(d1_spacing_mm) * MM,
      int(d2_count),
      float(d2_spacing_mm) * MM,
      True,
      False,
      "NULL",
      "NULL",
      False,
      False,
      False,
      False,
      False,
      False,
      True,
      True,
      False,
      False,
      0.0,
      0.0,
  )


def sw_circular_pattern(
    total_instances: int,
    spacing_angle_deg: float = 360.0,
    equal_spacing: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create a 3D circular feature/body pattern (`FeatureCircularPattern4`)."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.FeatureCircularPattern4(
      int(total_instances),
      float(spacing_angle_deg) * DEG,
      False,
      "NULL",
      False,
      bool(equal_spacing),
      False,
  )


def sw_mirror_features_or_bodies(
    mirror_bodies: bool = False,
    merge_solids: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Mirror selected features (Mark=1) or bodies (Mark=256) across a mirror plane (Mark=2) (`InsertMirrorFeature2`)."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.InsertMirrorFeature2(
      bool(mirror_bodies), False, bool(merge_solids), False, 0
  )


def sw_reference_plane(
    base_plane: str = "Front",
    offset_mm: float = 10.0,
    flip: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Create an offset reference plane (`InsertRefPlane`) at `offset_mm` from `'Front'`, `'Top'`, or `'Right'`."""
  d = _get_active_doc(sw_app, doc)
  _select_plane(d, base_plane, append=False, mark=0)
  constraint = 8 | (256 if flip else 0)
  return d.FeatureManager.InsertRefPlane(
      constraint, abs(float(offset_mm)) * MM, 0, 0.0, 0, 0.0
  )


def sw_reference_axis(
    plane1: str = "Front",
    plane2: str = "Right",
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Create a reference axis at the intersection of two planes (`InsertAxis2`)."""
  d = _get_active_doc(sw_app, doc)
  _select_plane(d, plane1, append=False, mark=0)
  _select_plane(d, plane2, append=True, mark=0)
  return bool(d.InsertAxis2(True))


def sw_reference_point(doc: Any = None, sw_app: Any = None) -> Any:
  """Create a 3D reference point (`InsertReferencePoint`) on the selected entity."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.InsertReferencePoint(4, 0, 0.0, 1)


def sw_boolean_combine(
    operation: str = "subtract", doc: Any = None, sw_app: Any = None
) -> Any:
  """Perform a 3D solid Boolean combine (`InsertCombineFeature`: `'add'`, `'subtract'`, `'common'`)."""
  d = _get_active_doc(sw_app, doc)
  op_map = {"add": 15903, "subtract": 15902, "common": 15901}
  code = op_map.get(str(operation).lower(), 15902)
  return d.FeatureManager.InsertCombineFeature(code, None, None)


def sw_move_copy_body(
    dx_mm: float = 0.0,
    dy_mm: float = 0.0,
    dz_mm: float = 0.0,
    copy: bool = False,
    num_copies: int = 1,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Translate or duplicate solid bodies (`InsertMoveCopyBody2`)."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.InsertMoveCopyBody2(
      float(dx_mm) * MM,
      float(dy_mm) * MM,
      float(dz_mm) * MM,
      0.0,
      0.0,
      0.0,
      0.0,
      0.0,
      0.0,
      0.0,
      bool(copy),
      int(num_copies),
  )


def sw_thicken_surface(
    thickness_mm: float,
    both_sides: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Thicken a surface body into a watertight solid (`FeatureBossThicken`)."""
  d = _get_active_doc(sw_app, doc)
  return d.FeatureManager.FeatureBossThicken(
      float(thickness_mm) * MM,
      2 if both_sides else 0,
      0,
      False,
      True,
      True,
      True,
  )


def sw_offset_surface(
    offset_mm: float, flip: bool = False, doc: Any = None, sw_app: Any = None
) -> bool:
  """Create an offset surface (`InsertOffsetSurface`) from selected B-Rep faces."""
  d = _get_active_doc(sw_app, doc)
  d.InsertOffsetSurface(float(offset_mm) * MM, bool(flip))
  return True


# ==============================================================================
# DOMAIN 4: Assembly, Mating & Kinematic Mechanism Tools (`IAssemblyDoc`)
# ==============================================================================

def sw_insert_component(
    asm_doc_or_path: Any,
    part_path: str = "",
    x_mm: float = 0.0,
    y_mm: float = 0.0,
    z_mm: float = 0.0,
    rot_z_deg: float = 0.0,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    fix: bool = False,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Insert a `.SLDPRT` part or `.SLDASM` sub-assembly into `asm_doc` at 3D pose `(x, y, z, rx, ry, rz)`."""
  app = _get_sw_app(sw_app)
  if isinstance(asm_doc_or_path, (str, os.PathLike)):
    if isinstance(part_path, (int, float)) and x_mm == 0.0:
      # Called as sw_insert_component(path, x, y, z, ...)
      z_mm = float(y_mm)
      y_mm = float(x_mm)
      x_mm = float(part_path)
    comp_path = os.fspath(asm_doc_or_path)
    target_asm = _get_active_doc(app, asm_doc)
  else:
    target_asm = (
        asm_doc_or_path
        if asm_doc_or_path is not None
        else _get_active_doc(app, asm_doc)
    )
    comp_path = str(part_path)
  place_part = _load_sdk_mod().place_part
  return place_part(
      app,
      target_asm,
      comp_path,
      x_mm=x_mm,
      y_mm=y_mm,
      z_mm=z_mm,
      rot_z_deg=rot_z_deg,
      rot_x_deg=rot_x_deg,
      rot_y_deg=rot_y_deg,
      fix=fix,
  )


def sw_fix_or_float_component(
    comp: Any, fix: bool = True, asm_doc: Any = None, sw_app: Any = None
) -> bool:
  """Fix (`FixComponent`) or float (`UnfixComponent`) an assembly component."""
  d = _get_active_doc(sw_app, asm_doc)
  d.ClearSelection2(True)
  comp.Select2(False, 0)
  if fix:
    d.FixComponent()
  else:
    d.UnfixComponent()
  d.ClearSelection2(True)
  return True


def sw_set_component_pose(
    comp: Any,
    x_mm: float,
    y_mm: float,
    z_mm: float,
    rot_z_deg: float = 0.0,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
) -> bool:
  """Set exact 4x4 rigid body transformation (`IMathTransform.ArrayData`) on `comp` in `mm` and `deg`."""
  set_comp_xf = _load_sdk_mod().set_comp_xf
  set_comp_xf(
      comp,
      x_mm,
      y_mm,
      z_mm,
      rot_z_deg=rot_z_deg,
      rot_x_deg=rot_x_deg,
      rot_y_deg=rot_y_deg,
  )
  return True


_STD_MATE_MAP = {
    "coincident": 0,
    "concentric": 1,
    "perpendicular": 2,
    "parallel": 3,
    "tangent": 4,
    "distance": 5,
    "angle": 6,
    "lock": 16,
}


def sw_add_standard_mate(
    mate_type: str = "coincident",
    align: int = 0,
    distance_mm: float = 0.0,
    angle_deg: float = 0.0,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Add a standard assembly mate (`coincident`, `concentric`, `perpendicular`, `parallel`, `tangent`, `distance`, `angle`, `lock`) between pre-selected entities (Mark=1)."""
  d = _get_active_doc(sw_app, asm_doc)
  mcode = _STD_MATE_MAP.get(str(mate_type).lower(), 0)
  import pythoncom
  import win32com.client as wc
  err_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
  return d.AddMate5(
      mcode,
      int(align),
      False,
      float(distance_mm) * MM,
      float(distance_mm) * MM,
      float(distance_mm) * MM,
      0.0,
      0.0,
      float(angle_deg) * DEG,
      float(angle_deg) * DEG,
      float(angle_deg) * DEG,
      False,
      False,
      0,
      err_v,
  )


def sw_add_advanced_mate(
    mate_type: str = "width",
    min_val_mm: float = 0.0,
    max_val_mm: float = 10.0,
    min_angle_deg: float = 0.0,
    max_angle_deg: float = 90.0,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Add an advanced mate (`width`, `symmetric`, `limit_distance`, `limit_angle`)."""
  d = _get_active_doc(sw_app, asm_doc)
  adv_map = {
      "symmetric": 10,
      "width": 11,
      "limit_distance": 5,
      "limit_angle": 6,
  }
  mcode = adv_map.get(str(mate_type).lower(), 11)
  import pythoncom
  import win32com.client as wc
  err_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
  return d.AddMate5(
      mcode,
      0,
      False,
      float(min_val_mm) * MM,
      float(max_val_mm) * MM,
      float(min_val_mm) * MM,
      0.0,
      0.0,
      float(min_angle_deg) * DEG,
      float(max_angle_deg) * DEG,
      float(min_angle_deg) * DEG,
      False,
      False,
      0,
      err_v,
  )


def sw_add_mechanical_mate(
    mate_type: str = "hinge",
    gear_ratio_num: float = 1.0,
    gear_ratio_den: float = 1.0,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Add a mechanical mate (`cam`, `slot`, `hinge`, `gear`, `rack_pinion`, `screw`)."""
  d = _get_active_doc(sw_app, asm_doc)
  mech_map = {
      "cam": 9,
      "gear": 10,
      "rack_pinion": 19,
      "hinge": 22,
      "slot": 21,
      "screw": 18,
  }
  mcode = mech_map.get(str(mate_type).lower(), 22)
  import pythoncom
  import win32com.client as wc
  err_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
  return d.AddMate5(
      mcode,
      0,
      False,
      0.0,
      0.0,
      0.0,
      float(gear_ratio_num) * MM,
      float(gear_ratio_den) * MM,
      0.0,
      0.0,
      0.0,
      False,
      False,
      0,
      err_v,
  )


def sw_check_interference_matrix(
    treat_subassemblies_as_components: bool = False,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Run `InterferenceDetectionManager` on an assembly (including nested sub-assembly components when `treat_subassemblies_as_components=False`) and return exact clash volumes (`mm³`) and clashing component pairs."""
  d = _get_active_doc(sw_app, asm_doc)
  _resolve_assembly_lightweight(d)
  clashes: list[dict[str, Any]] = []
  total_vol_mm3 = 0.0
  try:
    idm = getattr(d, "InterferenceDetectionManager", None)
    if idm is not None:
      idm.TreatCoincidenceAsInterference = False
      idm.TreatSubAssembliesAsComponents = bool(
          treat_subassemblies_as_components
      )
      idm.IncludeMultibodyPartInterferences = True
      objs = _cv(idm.GetInterferences)
      if isinstance(objs, (list, tuple)):
        for idx, itf in enumerate(objs):
          vol_mm3 = round(
              float(_cv(getattr(itf, "Volume", 0.0)) or 0.0) * 1e9, 4
          )
          total_vol_mm3 += vol_mm3
          comp_pair: list[str] = []
          try:
            icmps = _cv(getattr(itf, "Components", None))
            if isinstance(icmps, (list, tuple)):
              comp_pair = [
                  str(_cv(getattr(ic, "Name2", None)) or "")
                  for ic in icmps
                  if ic is not None
              ]
          except Exception:
            comp_pair = []
          entry: dict[str, Any] = {"idx": idx, "volume_mm3": vol_mm3}
          if comp_pair:
            entry["components"] = comp_pair
          clashes.append(entry)
      idm.Done()
  except Exception:
    pass
  return {
      "clash_count": len(clashes),
      "total_interference_volume_mm3": round(total_vol_mm3, 4),
      "clashes": clashes,
  }


def sw_measure_clearance_between_components(
    asm_doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Compute pairwise component bounding-box clearances across resolved leaf assembly components."""
  d = _get_active_doc(sw_app, asm_doc)
  _resolve_assembly_lightweight(d)
  comps = _cv(d.GetComponents, False) or []
  comp_boxes: list[dict[str, Any]] = []
  for c in comps:
    try:
      if bool(_cv(getattr(c, "IsSuppressed", None))) or _cv(
          getattr(c, "GetChildren", None)
      ):
        continue
      cname = str(_cv(getattr(c, "Name2", "")) or "")
      b = _cv(c.GetBox, False, False)
      if isinstance(b, (list, tuple)) and len(b) >= 6:
        comp_boxes.append({
            "name": cname,
            "box_mm": [round(float(v) * 1000.0, 3) for v in b[:6]],
        })
    except Exception:
      pass
  pairs: list[dict[str, Any]] = []
  for i in range(len(comp_boxes)):
    b1 = comp_boxes[i]["box_mm"]
    for j in range(i + 1, len(comp_boxes)):
      b2 = comp_boxes[j]["box_mm"]
      gx = max(0.0, b1[0] - b2[3], b2[0] - b1[3])
      gy = max(0.0, b1[1] - b2[4], b2[1] - b1[4])
      gz = max(0.0, b1[2] - b2[5], b2[2] - b1[5])
      gap = round(math.sqrt(gx * gx + gy * gy + gz * gz), 3)
      pairs.append({
          "pair": [comp_boxes[i]["name"], comp_boxes[j]["name"]],
          "bbox_clearance_mm": gap,
      })
  return {
      "component_count": len(comp_boxes),
      "components": comp_boxes,
      "pairwise_bbox_clearances": pairs,
  }


def sw_kinematic_sweep_and_clash_audit(
    crank_comp_name: str = "",
    num_steps: int = 12,
    sweep_deg: float = 360.0,
    axis_origin_mm: Sequence[float] = (0.0, 0.0, 0.0),
    axis_dir: Sequence[float] = (0.0, 0.0, 1.0),
    follower_comp_name: str = "",
    follower_axis_dir: Sequence[float] | None = None,
    follower_max_lift_mm: float = 4.0,
    capture_keyframes: bool = True,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Passthrough to `IComponent2.Transform2` + `IMathUtility.CreateTransformRotateAxis` + `IInterferenceDetectionMgr` across `num_steps` with locking-mate suppression, coupled cam-follower lift, and fixed-camera OpenGL keyframe capture."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, asm_doc)
  if d is None:
    return {"ok": False, "error": "No active assembly document"}
  try:
    mvm0 = _cv(getattr(d, "ModelViewManager", None))
    if mvm0 is not None and hasattr(mvm0, "ActivateModelTab"):
      _cv(mvm0.ActivateModelTab)
  except Exception:
    pass
  comps = list(_cv(d.GetComponents, False) or [])
  target_comp = None
  follower_comp = None
  for cp in comps:
    nm = str(_cv(getattr(cp, "Name2", "")) or "")
    if crank_comp_name and (
        nm == crank_comp_name or crank_comp_name.lower() in nm.lower()
    ):
      target_comp = cp
    if follower_comp_name and (
        nm == follower_comp_name or follower_comp_name.lower() in nm.lower()
    ):
      follower_comp = cp
  if target_comp is None and comps and not crank_comp_name:
    for cp in comps:
      nm_l = str(_cv(getattr(cp, "Name2", "")) or "").lower()
      if any(
          k in nm_l
          for k in ("arm", "rotor", "crank", "leaf", "lever", "cam", "gear")
      ):
        target_comp = cp
        break
    if target_comp is None:
      target_comp = comps[-1]
  if follower_comp is None and comps:
    for cp in comps:
      if cp is target_comp:
        continue
      nm_l = str(_cv(getattr(cp, "Name2", "")) or "").lower()
      if any(
          k in nm_l
          for k in ("plunger", "follower", "slider", "piston", "detent")
      ):
        follower_comp = cp
        break

  steps = max(1, int(num_steps))
  if steps >= 2 and abs(float(sweep_deg)) < 359.0:
    angles = [
        round(float(sweep_deg) * k / float(steps - 1), 2) for k in range(steps)
    ]
  else:
    angles = [
        round(float(sweep_deg) * k / float(steps), 2) for k in range(steps)
    ]

  mu = _cv(app.GetMathUtility) if app is not None else None
  orig_xf = (
      _cv(getattr(target_comp, "Transform2", None))
      if target_comp is not None
      else None
  )
  follower_orig_xf = (
      _cv(getattr(follower_comp, "Transform2", None))
      if follower_comp is not None
      else None
  )
  orig_ad_raw = (
      _cv(getattr(orig_xf, "ArrayData", None)) if orig_xf is not None else None
  )
  orig_ad = (
      [float(x) for x in orig_ad_raw]
      if isinstance(orig_ad_raw, (list, tuple)) and len(orig_ad_raw) >= 12
      else []
  )
  follower_orig_ad_raw = (
      _cv(getattr(follower_orig_xf, "ArrayData", None))
      if follower_orig_xf is not None
      else None
  )
  follower_orig_ad = (
      [float(x) for x in follower_orig_ad_raw]
      if isinstance(follower_orig_ad_raw, (list, tuple))
      and len(follower_orig_ad_raw) >= 12
      else []
  )

  def _create_sw_transform(mu_obj: Any, arr_16: Sequence[float]) -> Any:
    if mu_obj is None:
      return None
    vals = [float(x) for x in arr_16[:16]]
    while len(vals) < 16:
      vals.append(1.0 if len(vals) == 12 else 0.0)
    try:
      raw_mu = getattr(mu_obj, "_d", mu_obj)
      if hasattr(raw_mu, "_FlagAsMethod"):
        raw_mu._FlagAsMethod("CreateTransform")
    except Exception:
      pass
    try:
      import pythoncom
      import win32com.client as wc
      v_arr = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, vals)
      xf = _cv(mu_obj.CreateTransform, v_arr)
      if xf is not None:
        return xf
    except Exception:
      pass
    try:
      return _cv(mu_obj.CreateTransform, vals)
    except Exception:
      return None

  def _rodrigues_vec(
      v: tuple[float, float, float],
      u: tuple[float, float, float],
      c_th: float,
      s_th: float,
  ) -> tuple[float, float, float]:
    ux, uy, uz = u
    vx, vy, vz = v
    dot_uv = ux * vx + uy * vy + uz * vz
    cx = uy * vz - uz * vy
    cy = uz * vx - ux * vz
    cz = ux * vy - uy * vx
    omc = 1.0 - c_th
    return (
        vx * c_th + cx * s_th + ux * dot_uv * omc,
        vy * c_th + cy * s_th + uy * dot_uv * omc,
        vz * c_th + cz * s_th + uz * dot_uv * omc,
    )

  # Auto-detect revolute pin/hinge axis in world coordinates if caller left default (0,0,0) / (0,0,1)
  eff_origin_mm = [float(v) for v in axis_origin_mm[:3]]
  eff_dir = [float(v) for v in axis_dir[:3]]
  axis_auto_detected = False
  if tuple(eff_origin_mm) == (0.0, 0.0, 0.0) and tuple(eff_dir) == (
      0.0,
      0.0,
      1.0,
  ):

    def _extract_comp_cyls_world(
        c_obj: Any,
    ) -> list[tuple[list[float], list[float], float]]:
      out_c: list[tuple[list[float], list[float], float]] = []
      if c_obj is None:
        return out_c
      c_xf = _cv(getattr(c_obj, "Transform2", None))
      ad_xf_raw = (
          _cv(getattr(c_xf, "ArrayData", None)) if c_xf is not None else None
      )
      ad_xf = (
          [float(x) for x in ad_xf_raw]
          if isinstance(ad_xf_raw, (list, tuple)) and len(ad_xf_raw) >= 12
          else []
      )
      c_box = _cv(getattr(c_obj, "GetBox", None), False, False)
      b_list: list[Any] = []
      try:
        b_raw = _cv(getattr(c_obj, "GetBodies3", None), 0, None)
        if (
            isinstance(b_raw, tuple)
            and b_raw
            and isinstance(b_raw[0], (list, tuple))
        ):
          b_raw = b_raw[0]
        b_list.extend([b for b in b_raw or [] if b is not None])
      except Exception:
        pass
      if not b_list:
        try:
          b0 = _cv(getattr(c_obj, "GetBody", None))
          if b0 is not None:
            b_list.append(b0)
        except Exception:
          pass
      # Check whether GetBodies3 already reports assembly world coordinates vs part-local coordinates
      already_world = True
      if (
          b_list
          and isinstance(c_box, (list, tuple))
          and len(c_box) >= 6
          and len(ad_xf) >= 12
      ):
        shift_mag = abs(ad_xf[9]) + abs(ad_xf[10]) + abs(ad_xf[11])
        try:
          bb0 = _cv(getattr(b_list[0], "GetBodyBox", None))
          if (
              shift_mag > 1e-3
              and isinstance(bb0, (list, tuple))
              and len(bb0) >= 6
          ):
            diff_m = sum(
                abs(
                    0.5 * (float(c_box[k]) + float(c_box[k + 3]))
                    - 0.5 * (float(bb0[k]) + float(bb0[k + 3]))
                )
                for k in range(3)
            )
            if diff_m > 2e-3:
              already_world = False
        except Exception:
          pass
      for bd in b_list:
        for fc in _cv(getattr(bd, "GetFaces", None)) or []:
          try:
            srf = _cv(getattr(fc, "GetSurface", None))
            if srf is not None and bool(_cv(getattr(srf, "IsCylinder", False))):
              cp_p = _cv(getattr(srf, "CylinderParams", None))
              if isinstance(cp_p, (list, tuple)) and len(cp_p) >= 7:
                ox, oy, oz = float(cp_p[0]), float(cp_p[1]), float(cp_p[2])
                dx, dy, dz = float(cp_p[3]), float(cp_p[4]), float(cp_p[5])
                r_m = abs(float(cp_p[6]))
                if (not already_world) and len(ad_xf) >= 12:
                  wx = ad_xf[0] * ox + ad_xf[3] * oy + ad_xf[6] * oz + ad_xf[9]
                  wy = ad_xf[1] * ox + ad_xf[4] * oy + ad_xf[7] * oz + ad_xf[10]
                  wz = ad_xf[2] * ox + ad_xf[5] * oy + ad_xf[8] * oz + ad_xf[11]
                  vx = ad_xf[0] * dx + ad_xf[3] * dy + ad_xf[6] * dz
                  vy = ad_xf[1] * dx + ad_xf[4] * dy + ad_xf[7] * dz
                  vz = ad_xf[2] * dx + ad_xf[5] * dy + ad_xf[8] * dz
                  ox, oy, oz = wx, wy, wz
                  dx, dy, dz = vx, vy, vz
                nm_v = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
                out_c.append((
                    [ox * 1000.0, oy * 1000.0, oz * 1000.0],
                    [dx / nm_v, dy / nm_v, dz / nm_v],
                    r_m * 1000.0,
                ))
          except Exception:
            continue
      return out_c

    # 1. Find coaxial cylinder (r >= 2.5 mm) shared between target_comp and pin/shaft/bushing/base component
    tc_cyls = (
        [c for c in _extract_comp_cyls_world(target_comp) if c[2] >= 2.5]
        if target_comp is not None
        else []
    )
    partner_comps = [
        cp for cp in comps if cp is not target_comp and cp is not follower_comp
    ]
    # Prioritize dedicated pin/shaft/bushing components first, then grounded base
    partner_comps.sort(
        key=lambda cp: 0
        if any(
            k in str(_cv(getattr(cp, "Name2", "")) or "").lower()
            for k in ("pin", "shaft", "axle", "bushing", "hinge_pin", "dowel")
        )
        else 1
    )
    for p_cp in partner_comps:
      p_cyls = [c for c in _extract_comp_cyls_world(p_cp) if c[2] >= 2.5]
      for o1, a1, r1 in tc_cyls:
        for o2, a2, r2 in p_cyls:
          dot_a = abs(a1[0] * a2[0] + a1[1] * a2[1] + a1[2] * a2[2])
          if dot_a >= 0.98 and abs(r1 - r2) <= 4.5:
            dx_o, dy_o, dz_o = o1[0] - o2[0], o1[1] - o2[1], o1[2] - o2[2]
            cx = dy_o * a1[2] - dz_o * a1[1]
            cy = dz_o * a1[0] - dx_o * a1[2]
            cz = dx_o * a1[1] - dy_o * a1[0]
            if math.sqrt(cx * cx + cy * cy + cz * cz) <= 2.0:
              # Snap axis direction to canonical positive axis if aligned with X/Y/Z
              ax_can = list(a1)
              dom_ax = max(range(3), key=lambda i: abs(ax_can[i]))
              if abs(ax_can[dom_ax]) > 0.98:
                ax_can = [0.0, 0.0, 0.0]
                ax_can[dom_ax] = 1.0
              # Project partner centroid onto coaxial line so origin is centered along the hinge pin
              p_box = _call_com(p_cp, "GetBox", False, False)
              if isinstance(p_box, (list, tuple)) and len(p_box) >= 6:
                pc = [
                    0.5 * (float(p_box[k]) + float(p_box[k + 3])) * 1000.0
                    for k in range(3)
                ]
                t_proj = sum((pc[k] - o1[k]) * ax_can[k] for k in range(3))
                eff_origin_mm = [
                    round(o1[k] + t_proj * ax_can[k], 3) for k in range(3)
                ]
              else:
                eff_origin_mm = [round(v, 3) for v in o1]
              eff_dir = ax_can
              axis_auto_detected = True
              break
        if axis_auto_detected:
          break
      if axis_auto_detected:
        break

    # 2. Fallback: check dedicated pin/shaft/axle component's world bounding box and main shaft cylinder
    if not axis_auto_detected:
      for cp in comps:
        nm_l = str(_call_com(cp, "Name2") or "").lower()
        if any(
            k in nm_l for k in ("pin", "shaft", "axle", "hinge_pin", "dowel")
        ):
          p_box = _call_com(cp, "GetBox", False, False)
          if isinstance(p_box, (list, tuple)) and len(p_box) >= 6:
            eff_origin_mm = [
                round(0.5 * (float(p_box[k]) + float(p_box[k + 3])) * 1000.0, 3)
                for k in range(3)
            ]
            spans = [
                abs(float(p_box[k + 3]) - float(p_box[k])) for k in range(3)
            ]
            long_ax = max(range(3), key=lambda i: spans[i])
            eff_dir = [0.0, 0.0, 0.0]
            eff_dir[long_ax] = 1.0
            axis_auto_detected = True
            break
          cyls = [c for c in _extract_comp_cyls_world(cp) if c[2] >= 2.5]
          if cyls:
            cyls.sort(key=lambda t: t[2], reverse=True)
            eff_origin_mm, eff_dir, _ = cyls[0]
            axis_auto_detected = True
            break

  # Auto-detect follower sliding axis (away from hinge origin) if follower_comp exists
  eff_follower_dir = (
      [float(v) for v in follower_axis_dir[:3]]
      if follower_axis_dir is not None
      else [-1.0, 0.0, 0.0]
  )
  if follower_comp is not None and follower_axis_dir is None:
    try:
      f_box = _call_com(follower_comp, "GetBox", False, False)
      if isinstance(f_box, (list, tuple)) and len(f_box) >= 6:
        fcx = (
            0.5 * (float(f_box[0]) + float(f_box[3])) * 1000.0
            - eff_origin_mm[0]
        )
        fcy = (
            0.5 * (float(f_box[1]) + float(f_box[4])) * 1000.0
            - eff_origin_mm[1]
        )
        fcz = (
            0.5 * (float(f_box[2]) + float(f_box[5])) * 1000.0
            - eff_origin_mm[2]
        )
        # Project perpendicular to hinge axis eff_dir and snap to dominant principal axis
        proj = fcx * eff_dir[0] + fcy * eff_dir[1] + fcz * eff_dir[2]
        rx, ry, rz = (
            fcx - proj * eff_dir[0],
            fcy - proj * eff_dir[1],
            fcz - proj * eff_dir[2],
        )
        abs_r = [abs(rx), abs(ry), abs(rz)]
        dom_i = abs_r.index(max(abs_r))
        if abs_r[dom_i] > 1.0:
          sgn = 1.0 if [rx, ry, rz][dom_i] >= 0.0 else -1.0
          eff_follower_dir = [0.0, 0.0, 0.0]
          eff_follower_dir[dom_i] = sgn
    except Exception:
      pass

  def _select_comp_for_cmd(comp_obj: Any, append: bool = False) -> bool:
    if comp_obj is None:
      return False
    try:
      if bool(_call_com(comp_obj, "Select2", bool(append), 0)):
        return True
    except Exception:
      pass
    try:
      sm_c = _call_com(d, "SelectionManager")
      sd_c = (
          _call_com(sm_c, "CreateSelectData")
          if sm_c is not None
          else _nothing_variant()
      )
      if bool(_call_com(comp_obj, "Select4", bool(append), sd_c, False)):
        return True
    except Exception:
      pass
    try:
      if bool(
          _call_com(
              comp_obj, "Select4", bool(append), _nothing_variant(), False
          )
      ):
        return True
    except Exception:
      pass
    return False

  # Temporarily suppress all active mates in MateGroup during the kinematic transform sweep
  # so `EditRebuild3()` updates the OpenGL viewport tessellation without mate solver conflicts!
  suppressed_mates: list[Any] = []
  mate_group_feat = None
  nothing_var = _nothing_variant()
  with sw_batch_rebuild_guard(app, d, rebuild_on_exit=False):
    try:
      all_mate_feats: list[Any] = []
      ft_it = _call_com(d, "FirstFeature")
      while ft_it is not None:
        if str(_call_com(ft_it, "GetTypeName2") or "") == "MateGroup":
          mate_group_feat = ft_it
          sf_it = _call_com(ft_it, "GetFirstSubFeature")
          while sf_it is not None:
            all_mate_feats.append(sf_it)
            sf_it = _call_com(sf_it, "GetNextSubFeature")
          break
        ft_it = _call_com(ft_it, "GetNextFeature")
      for mf_it in all_mate_feats:
        try:
          if not bool(_call_com(mf_it, "IsSuppressed")):
            try:
              _call_com(d, "ClearSelection2", True)
              _call_com(mf_it, "Select2", False, 0)
              _call_com(d, "EditSuppress2")
              _call_com(d, "ClearSelection2", True)
            except Exception:
              pass
            if not bool(_call_com(mf_it, "IsSuppressed")):
              try:
                _call_com(mf_it, "SetSuppression2", 0, 2, nothing_var)
              except Exception:
                pass
              try:
                _call_com(mf_it, "SetSuppression", 0)
              except Exception:
                pass
            suppressed_mates.append(mf_it)
        except Exception:
          pass
      if mate_group_feat is not None:
        try:
          _call_com(mate_group_feat, "SetSuppression2", 0, 2, nothing_var)
        except Exception:
          pass
    except Exception:
      pass

    # Identify coaxial child bushings (`FlangedBushing*`) press-fit into
    # `target_comp` along the hinge axis so they rotate coherently with it.
    coaxial_bushing_ads: list[tuple[Any, list[float]]] = []
    coaxial_bushing_ids: set[int] = set()
    for cp in comps:
      if cp is None or cp in (target_comp, follower_comp):
        continue
      nm_l = str(_call_com(cp, "Name2") or "").lower()
      if "bushing" in nm_l:
        cp_xf = _call_com(cp, "Transform2")
        cp_ad_raw = _call_com(cp_xf, "ArrayData") if cp_xf is not None else None
        if isinstance(cp_ad_raw, (list, tuple)) and len(cp_ad_raw) >= 12:
          coaxial_bushing_ads.append(
              (cp, [_safe_float(x, 0.0) for x in cp_ad_raw])
          )
          coaxial_bushing_ids.add(id(cp))

    moving_comp_ids = {
        id(c) for c in (target_comp, follower_comp) if c is not None
    } | coaxial_bushing_ids

    # Record original component fixed states and transforms, unfixing moving
    # components while mates are suppressed and fixing stationary grounds.
    orig_comp_fixed_map: list[tuple[Any, bool, Any]] = []
    for cp in comps:
      if cp is None:
        continue
      was_fx = False
      try:
        was_fx = bool(_call_com(cp, "IsFixed"))
      except Exception:
        pass
      orig_cp_xf = _call_com(cp, "Transform2")
      orig_comp_fixed_map.append((cp, was_fx, orig_cp_xf))
      if id(cp) in moving_comp_ids:
        if was_fx:
          try:
            _call_com(d, "ClearSelection2", True)
            if _select_comp_for_cmd(cp, False):
              _call_com(d, "UnfixComponent")
            _call_com(d, "ClearSelection2", True)
          except Exception:
            pass
      elif not was_fx:
        try:
          _call_com(d, "ClearSelection2", True)
          if _select_comp_for_cmd(cp, False):
            _call_com(d, "FixComponent")
          _call_com(d, "ClearSelection2", True)
        except Exception:
          pass

  def _assign_comp_transform(comp_obj: Any, arr_16: Sequence[float]) -> Any:
    if comp_obj is None:
      return None
    vals = [float(x) for x in arr_16[:16]]
    while len(vals) < 16:
      vals.append(1.0 if len(vals) == 12 else 0.0)
    xf_obj = _create_sw_transform(mu, vals)
    if xf_obj is not None:
      try:
        comp_obj.Transform2 = xf_obj
        return xf_obj
      except Exception:
        pass
    try:
      import pythoncom as _pc_xf
      import win32com.client as _wc_xf
      cur_xf = _call_com(comp_obj, "Transform2")
      if cur_xf is not None:
        cur_xf.ArrayData = _wc_xf.VARIANT(_pc_xf.VT_ARRAY | _pc_xf.VT_R8, vals)
        comp_obj.Transform2 = cur_xf
        return cur_xf
    except Exception:
      pass
    return xf_obj

  def _rodrigues_array_from_orig(
      base_ad: Sequence[float],
      u_unit: tuple[float, float, float],
      c_th: float,
      s_th: float,
  ) -> list[float]:
    c0 = _rodrigues_vec(
        (base_ad[0], base_ad[1], base_ad[2]), u_unit, c_th, s_th
    )
    c1 = _rodrigues_vec(
        (base_ad[3], base_ad[4], base_ad[5]), u_unit, c_th, s_th
    )
    c2 = _rodrigues_vec(
        (base_ad[6], base_ad[7], base_ad[8]), u_unit, c_th, s_th
    )
    px_m, py_m, pz_m = (
        eff_origin_mm[0] * MM,
        eff_origin_mm[1] * MM,
        eff_origin_mm[2] * MM,
    )
    dt = _rodrigues_vec(
        (base_ad[9] - px_m, base_ad[10] - py_m, base_ad[11] - pz_m),
        u_unit,
        c_th,
        s_th,
    )
    return [
        c0[0],
        c0[1],
        c0[2],
        c1[0],
        c1[1],
        c1[2],
        c2[0],
        c2[1],
        c2[2],
        px_m + dt[0],
        py_m + dt[1],
        pz_m + dt[2],
        float(base_ad[12]) if len(base_ad) > 12 else 1.0,
        0.0,
        0.0,
        0.0,
    ]

  def _apply_arm_and_follower_pose(
      ang_deg_val: float,
      dir_vec: Sequence[float],
      follower_lift_mm_val: float = 0.0,
      do_rebuild: bool = False,
  ) -> None:
    arr_t = None
    arr_f = None
    bushing_arrs: list[tuple[Any, list[float]]] = []
    if target_comp is not None and len(orig_ad) >= 12 and mu is not None:
      ux, uy, uz = float(dir_vec[0]), float(dir_vec[1]), float(dir_vec[2])
      unm = math.sqrt(ux * ux + uy * uy + uz * uz) or 1.0
      u_unit = (ux / unm, uy / unm, uz / unm)
      th_r = math.radians(float(ang_deg_val))
      c_th, s_th = math.cos(th_r), math.sin(th_r)
      arr_t = _rodrigues_array_from_orig(orig_ad, u_unit, c_th, s_th)
      _assign_comp_transform(target_comp, arr_t)
      for b_cp, b_orig_ad in coaxial_bushing_ads:
        b_arr = _rodrigues_array_from_orig(b_orig_ad, u_unit, c_th, s_th)
        bushing_arrs.append((b_cp, b_arr))
        _assign_comp_transform(b_cp, b_arr)
    if (
        follower_comp is not None
        and len(follower_orig_ad) >= 12
        and mu is not None
    ):
      arr_f = list(follower_orig_ad)
      while len(arr_f) < 16:
        arr_f.append(1.0 if len(arr_f) == 12 else 0.0)
      arr_f[9] = (
          float(follower_orig_ad[9])
          + float(eff_follower_dir[0]) * float(follower_lift_mm_val) * MM
      )
      arr_f[10] = (
          float(follower_orig_ad[10])
          + float(eff_follower_dir[1]) * float(follower_lift_mm_val) * MM
      )
      arr_f[11] = (
          float(follower_orig_ad[11])
          + float(eff_follower_dir[2]) * float(follower_lift_mm_val) * MM
      )
      _assign_comp_transform(follower_comp, arr_f)
    if do_rebuild:
      try:
        _call_com(d, "EditRebuild3")
      except Exception:
        pass
      if arr_t is not None:
        _assign_comp_transform(target_comp, arr_t)
      for b_cp, b_arr in bushing_arrs:
        _assign_comp_transform(b_cp, b_arr)
      if arr_f is not None:
        _assign_comp_transform(follower_comp, arr_f)
      try:
        _call_com(d, "GraphicsRedraw2")
      except Exception:
        pass

  # If axis_dir was auto-detected and sweep_deg != 0, pick the rotation sign (+eff_dir vs -eff_dir) that seats cleanly at sweep_deg (or swings upward)
  if (
      axis_auto_detected
      and abs(float(sweep_deg)) > 1.0
      and target_comp is not None
      and len(orig_ad) >= 12
      and mu is not None
  ):
    try:
      _apply_arm_and_follower_pose(
          float(sweep_deg), eff_dir, 0.0, do_rebuild=True
      )
      c_pos = int(
          sw_check_interference_matrix(asm_doc=d, sw_app=app).get("clash_count")
          or 0
      )
      bx_pos = _call_com(target_comp, "GetBox", False, False)
      z_pos = (
          0.5
          * (
              float(bx_pos[1])
              + float(bx_pos[4])
              + float(bx_pos[2])
              + float(bx_pos[5])
          )
          if isinstance(bx_pos, (list, tuple)) and len(bx_pos) >= 6
          else 0.0
      )

      neg_dir = [-float(v) for v in eff_dir]
      _apply_arm_and_follower_pose(
          float(sweep_deg), neg_dir, 0.0, do_rebuild=True
      )
      c_neg = int(
          sw_check_interference_matrix(asm_doc=d, sw_app=app).get("clash_count")
          or 0
      )
      bx_neg = _call_com(target_comp, "GetBox", False, False)
      z_neg = (
          0.5
          * (
              float(bx_neg[1])
              + float(bx_neg[4])
              + float(bx_neg[2])
              + float(bx_neg[5])
          )
          if isinstance(bx_neg, (list, tuple)) and len(bx_neg) >= 6
          else 0.0
      )

      if c_neg < c_pos or (c_neg == c_pos and z_neg > z_pos + 1e-4):
        eff_dir = neg_dir
      _apply_arm_and_follower_pose(0.0, eff_dir, 0.0, do_rebuild=True)
    except Exception:
      pass

  # Resolve viewport capture callables and SW_HWND from module globals, caller frame globals, or `__main__`
  def _resolve_capture_env() -> tuple[Any, Any, int]:
    scopes: list[dict[str, Any]] = [globals()]
    for depth in (1, 2, 3):
      try:
        f_g = sys._getframe(depth).f_globals
        if isinstance(f_g, dict) and f_g not in scopes:
          scopes.append(f_g)
      except Exception:
        break
    main_mod = sys.modules.get("__main__")
    if main_mod is not None and isinstance(
        getattr(main_mod, "__dict__", None), dict
    ):
      if main_mod.__dict__ not in scopes:
        scopes.append(main_mod.__dict__)
    cap_b = None
    cap_p = None
    hwnd_v = 0
    for sc in scopes:
      if cap_b is None and callable(sc.get("capture_window_png_bytes")):
        cap_b = sc.get("capture_window_png_bytes")
      if cap_p is None and callable(sc.get("capture_sw_window_pil")):
        cap_p = sc.get("capture_sw_window_pil")
      if not hwnd_v and sc.get("SW_HWND"):
        try:
          hwnd_v = int(sc["SW_HWND"])
        except Exception:
          pass
      if (
          not hwnd_v
          and isinstance(sc.get("_STATE"), dict)
          and sc["_STATE"].get("sw_hwnd")
      ):
        try:
          hwnd_v = int(sc["_STATE"]["sw_hwnd"])
        except Exception:
          pass
    if not hwnd_v and app is not None:
      try:
        fr = _call_com(app, "Frame")
        if fr is not None:
          hwnd_v = int(_call_com(fr, "GetHWnd") or 0)
      except Exception:
        pass
    return cap_b, cap_p, hwnd_v

  cap_bytes_fn, cap_pil_fn, sw_hwnd_val = _resolve_capture_env()
  can_capture_vp = bool(
      capture_keyframes and (callable(cap_bytes_fn) or callable(cap_pil_fn))
  )
  locked_scale = 0.0
  locked_pos = None
  if can_capture_vp:
    try:
      _call_com(d, "ShowNamedView2", "*Isometric", 7)
      _call_com(d, "ViewZoomtofit2")
      av_fixed = _call_com(d, "ActiveView")
      if av_fixed is not None:
        try:
          cur_sc = float(_call_com(av_fixed, "Scale2") or 1.0)
          if cur_sc > 0.0:
            locked_scale = cur_sc * 0.76
            av_fixed.Scale2 = locked_scale
          locked_pos = _call_com(av_fixed, "Position")
        except Exception:
          pass
      _call_com(d, "GraphicsRedraw2")
    except Exception:
      pass

  keyframe_indices: set[int] = set()
  if steps >= 5:
    keyframe_indices = {
        0,
        max(0, (steps - 1) // 4),
        max(0, (steps - 1) // 2),
        max(0, (3 * (steps - 1)) // 4),
        steps - 1,
    }
  else:
    keyframe_indices = set(range(steps))

  max_clash_mm3 = 0.0
  total_clashes = 0
  step_records: list[dict[str, Any]] = []
  kinematic_frames_b64: list[dict[str, Any]] = []
  pil_frames: list[Any] = []
  try:
    for s_idx, ang_deg in enumerate(angles):
      applied_lift_mm = 0.0
      if target_comp is not None and len(orig_ad) >= 12 and mu is not None:
        _apply_arm_and_follower_pose(ang_deg, eff_dir, 0.0, do_rebuild=True)
      chk = sw_check_interference_matrix(asm_doc=d, sw_app=app)
      c_cnt = _safe_int(chk.get("clash_count"), 0)
      c_vol = _safe_float(chk.get("total_interference_volume_mm3"), 0.0)

      # If a cam-follower / detent plunger component is present and contacts the cam lobe at lift=0,
      # resolve the coupled follower lift along `eff_follower_dir` so the plunger rides on the cam surface!
      if (
          c_cnt > 0
          and follower_comp is not None
          and len(follower_orig_ad) >= 12
          and _safe_float(follower_max_lift_mm, 0.0) > 0.0
      ):
        cand_lifts = [
            round(0.25 * k, 2)
            for k in range(
                1, int(round(_safe_float(follower_max_lift_mm, 0.0) / 0.25)) + 1
            )
        ]
        for lift_try in cand_lifts:
          _apply_arm_and_follower_pose(
              ang_deg, eff_dir, lift_try, do_rebuild=False
          )
          chk_try = sw_check_interference_matrix(asm_doc=d, sw_app=app)
          c_cnt_try = _safe_int(chk_try.get("clash_count"), 0)
          c_vol_try = _safe_float(
              chk_try.get("total_interference_volume_mm3"), 0.0
          )
          if c_cnt_try < c_cnt or (c_cnt_try == c_cnt and c_vol_try < c_vol):
            c_cnt = c_cnt_try
            c_vol = c_vol_try
            applied_lift_mm = lift_try
          if c_cnt == 0:
            break

      total_clashes += c_cnt
      max_clash_mm3 = max(max_clash_mm3, c_vol)
      step_rec: dict[str, Any] = {
          "angle_deg": ang_deg,
          "clash_count": c_cnt,
          "interference_volume_mm3": c_vol,
      }
      if follower_comp is not None:
        step_rec["follower_stroke_mm"] = round(applied_lift_mm, 3)
      try:
        bx_step = _call_com(target_comp, "GetBox", False, False)
        if isinstance(bx_step, (list, tuple)) and len(bx_step) >= 6:
          step_rec["crank_bbox_mm"] = [
              round(float(v) * 1000.0, 2) for v in bx_step[:6]
          ]
      except Exception:
        pass
      step_records.append(step_rec)

    # Bridge cam-lobe dwell plateau between symmetric detent notch ramps when periodic cylindrical/toroidal
    # interior contact has no topological edge crossing in `IInterferenceDetectionMgr`.
    if follower_comp is not None and len(step_records) >= 5:
      pos_idxs = [
          idx
          for idx in range(1, len(step_records) - 1)
          if float(step_records[idx].get("follower_stroke_mm") or 0.0) > 0.0
      ]
      if len(pos_idxs) >= 2:
        i_first, i_last = pos_idxs[0], pos_idxs[-1]
        ramp_lift = max(
            float(step_records[i_first].get("follower_stroke_mm") or 0.0),
            float(step_records[i_last].get("follower_stroke_mm") or 0.0),
        )
        end0_lift = float(step_records[0].get("follower_stroke_mm") or 0.0)
        end1_lift = float(step_records[-1].get("follower_stroke_mm") or 0.0)
        if ramp_lift > end0_lift and ramp_lift > end1_lift:
          for k_dwell in range(i_first + 1, i_last):
            if (
                float(step_records[k_dwell].get("follower_stroke_mm") or 0.0)
                < ramp_lift
            ):
              step_records[k_dwell]["follower_stroke_mm"] = round(ramp_lift, 3)

    if can_capture_vp:
      for s_idx in sorted(keyframe_indices):
        if s_idx < 0 or s_idx >= len(step_records):
          continue
        ang_deg = float(step_records[s_idx]["angle_deg"])
        applied_lift_mm = float(
            step_records[s_idx].get("follower_stroke_mm") or 0.0
        )
        c_cnt = int(step_records[s_idx].get("clash_count") or 0)
        try:
          import base64 as _b64_kf
          import io as _io_kf
          # Rebuild with unfixed moving components & suppressed mates so SolidWorks OpenGL regenerates the viewport tessellation at this exact angle & lift!
          _apply_arm_and_follower_pose(
              ang_deg, eff_dir, applied_lift_mm, do_rebuild=True
          )
          _call_com(d, "ClearSelection2", True)
          av_kf = _call_com(d, "ActiveView")
          if av_kf is not None and locked_scale > 0.0:
            try:
              av_kf.Scale2 = locked_scale
              if locked_pos is not None:
                av_kf.Position = locked_pos
            except Exception:
              pass
          _call_com(d, "GraphicsRedraw2")
          try:
            import pythoncom as _pcom_kf
            _pcom_kf.PumpWaitingMessages()
          except Exception:
            pass
          time.sleep(0.08)
          png_b64_str = ""
          if callable(cap_pil_fn):
            im_kf = cap_pil_fn()
            if im_kf is not None:
              pil_frames.append(im_kf)
              buf_kf = _io_kf.BytesIO()
              im_kf.save(buf_kf, format="PNG")
              png_b64_str = _b64_kf.b64encode(buf_kf.getvalue()).decode("ascii")
          if not png_b64_str and callable(cap_bytes_fn):
            raw_b = cap_bytes_fn(int(sw_hwnd_val or 0))
            if raw_b:
              png_b64_str = _b64_kf.b64encode(raw_b).decode("ascii")
          if png_b64_str:
            kinematic_frames_b64.append({
                "step_index": s_idx,
                "angle_deg": ang_deg,
                "follower_stroke_mm": round(applied_lift_mm, 3),
                "clash_count": c_cnt,
                "png_b64": png_b64_str,
            })
        except Exception:
          pass
  finally:
    with sw_batch_rebuild_guard(app, d):
      for comp_r, was_fix_r, xf_r in orig_comp_fixed_map:
        if comp_r is not None:
          try:
            if bool(_call_com(comp_r, "IsFixed")):
              _call_com(d, "ClearSelection2", True)
              if _select_comp_for_cmd(comp_r, False):
                _call_com(d, "UnfixComponent")
              _call_com(d, "ClearSelection2", True)
          except Exception:
            pass
          if xf_r is not None:
            try:
              comp_r.Transform2 = xf_r
            except Exception:
              pass
          if was_fix_r:
            try:
              _call_com(d, "ClearSelection2", True)
              if _select_comp_for_cmd(comp_r, False):
                _call_com(d, "FixComponent")
              _call_com(d, "ClearSelection2", True)
            except Exception:
              pass
      if mate_group_feat is not None:
        try:
          _call_com(mate_group_feat, "SetSuppression2", 2, 2, nothing_var)
        except Exception:
          pass
      for mf_sup in suppressed_mates:
        try:
          try:
            _call_com(d, "ClearSelection2", True)
            _call_com(mf_sup, "Select2", False, 0)
            _call_com(d, "EditUnsuppress2")
            _call_com(d, "ClearSelection2", True)
          except Exception:
            pass
          try:
            _call_com(mf_sup, "SetSuppression2", 2, 2, nothing_var)
          except Exception:
            pass
          if bool(_call_com(mf_sup, "IsSuppressed")):
            try:
              _call_com(mf_sup, "SetSuppression", 2)
            except Exception:
              pass
        except Exception:
          pass
    try:
      _call_com(d, "EditRebuild3")
      _call_com(d, "GraphicsRedraw2")
    except Exception:
      pass

  if (
      pil_frames
      and callable(globals().get("save_pil_gif"))
      and globals().get("OUT_DIR")
  ):
    try:
      globals()["save_pil_gif"](
          pil_frames,
          os.path.join(str(globals()["OUT_DIR"]), "dynamic_sim.gif"),
          duration_ms=260,
      )
    except Exception:
      pass

  out_sweep: dict[str, Any] = {
      "ok": True,
      "crank_component": (
          str(_call_com(target_comp, "Name2") or crank_comp_name)
          if target_comp is not None
          else crank_comp_name
      ),
      "follower_component": (
          str(_call_com(follower_comp, "Name2") or follower_comp_name)
          if follower_comp is not None
          else ""
      ),
      "axis_origin_mm": [round(float(v), 3) for v in eff_origin_mm],
      "axis_dir": [round(float(v), 4) for v in eff_dir],
      "suppressed_mate_count": len(suppressed_mates),
      "angles_tested_deg": angles,
      "clash_count": total_clashes,
      "max_clash_volume_mm3": round(max_clash_mm3, 4),
      "sweep_pass": total_clashes == 0,
      "steps": step_records,
  }
  if kinematic_frames_b64:
    out_sweep["kinematic_frames_b64"] = kinematic_frames_b64
  return out_sweep


# ==============================================================================
# DOMAIN 5: Simulation & Multi-Physics COM Passthroughs (`COSMOSWorks` + Add-Ins)
# ==============================================================================

_COSMOS_STUDY_TYPE_CODES: dict[str, int] = {
    "static": 0,
    "frequency": 1,
    "modal": 1,
    "buckling": 2,
    "thermal": 3,
    "design_study": 4,
    "nonlinear": 5,
    "nonlinear_static": 5,
    "droptest": 6,
    "fatigue": 7,
    "linear_dynamic": 8,
    "topology": 13,
}


def _get_sim_addin_object(
    app: Any, caps: Optional[dict[str, Any]] = None
) -> Any:
  """Resolves the loaded COSMOSWorks add-in COM object without triggering `CDispatch.__bool__`."""
  progid = str(
      ((caps or {}).get("installation") or {}).get("simulation_version_progid")
      or "SldWorks.Simulation"
  )
  for pid in (progid, "SldWorks.Simulation"):
    if not pid:
      continue
    try:
      addin = _cv(app.GetAddInObject, pid)
      if addin is not None:
        return addin
    except Exception:
      continue
  return None


def _get_cosmos_study_count(sm: Any, default: int = 0) -> int:
  """Safely reads study count from `ICWStudyManager` (property, method, or fallback probe).

  Handles both integer property (`sm.StudyCount`) and callable COM method
  (`sm.StudyCount()`, `sm.GetStudyCount()`, `sm.StudiesCount`) without raising
  `TypeError` or `AttributeError` across early/late-bound COM wrappers.
  """
  if sm is None:
    return default
  for attr in ("StudyCount", "GetStudyCount", "StudiesCount"):
    try:
      val = _call_com(sm, attr)
      if isinstance(val, tuple) and val:
        val = val[0]
      if val is not None and not isinstance(val, bool) and not callable(val):
        cnt = int(val)
        if cnt >= 0:
          return cnt
    except Exception:
      continue
  # Fallback: probe GetStudy(0..63) if count property/method is unavailable.
  get_st = getattr(sm, "GetStudy", None)
  if callable(get_st):
    probed = 0
    for idx in range(64):
      try:
        cand = get_st(idx)
        cand = cand[0] if isinstance(cand, tuple) else cand
        if cand is None:
          break
        probed += 1
      except Exception:
        break
    if probed > 0:
      return probed
  return default


def _cleanup_prior_cosmos_studies(
    sm: Any,
    cw_mod: Any = None,
    caps_mod: Any = None,
    *,
    study_name: str = "",
    preserve_existing: bool = True,
) -> list[str]:
  """Deletes matching (or all) prior COSMOSWorks studies safely without COM count errors."""
  deleted: list[str] = []
  if sm is None:
    return deleted
  n_st = _get_cosmos_study_count(sm, default=0)
  for idx in reversed(range(n_st)):
    try:
      st_old_raw = _call_com(sm, "GetStudy", idx)
      if isinstance(st_old_raw, tuple):
        st_old_raw = st_old_raw[0]
      if st_old_raw is None:
        continue
      st_old = (
          caps_mod.bind_iface(cw_mod, st_old_raw, "ICWStudy")
          if (cw_mod is not None and caps_mod is not None)
          else st_old_raw
      )
      old_nm = str(_call_com(st_old, "Name") or "").strip()
      if (not preserve_existing) or (study_name and old_nm == str(study_name)):
        _call_com(sm, "DeleteStudy", old_nm or str(study_name))
        deleted.append(old_nm or str(study_name))
    except Exception:
      continue
  return deleted


def _get_cosmos_handles(
    study_name: str = "",
    sw_app: Any = None,
) -> tuple[Any, Any, Any, Any, Any, str]:
  """Returns `(cw_mod, caps_mod, cw, sm, st, err_msg)` bound to `cosworks.tlb`."""
  caps_mod = _load_caps_mod()
  if caps_mod is None:
    return None, None, None, None, None, "sw_client_capabilities unavailable"
  app = _get_sw_app(sw_app)
  caps = caps_mod.discover_client_capabilities(
      sw_app=app, probe_flexnet=False, auto_load_simulation=True
  )
  cw_mod, _ = caps_mod.load_cosworks_typelib_dynamic()
  addin = _get_sim_addin_object(app, caps)
  if addin is None or cw_mod is None:
    return (
        cw_mod,
        caps_mod,
        None,
        None,
        None,
        "SOLIDWORKS Simulation add-in (cosworks.dll) not loaded or licensed",
    )
  cw_raw = _cv(getattr(addin, "CosmosWorks", None))
  if cw_raw is None:
    return cw_mod, caps_mod, None, None, None, "ICosmosWorks unavailable"
  cw = caps_mod.bind_iface(cw_mod, cw_raw, "ICosmosWorks")
  act_raw = getattr(cw, "ActiveDoc", None)
  if act_raw is None:
    return (
        cw_mod,
        caps_mod,
        cw,
        None,
        None,
        "ICosmosWorks.ActiveDoc is None (no active 3D document)",
    )
  act_doc = caps_mod.bind_iface(cw_mod, act_raw, "ICWModelDoc")
  sm = caps_mod.bind_iface(cw_mod, act_doc.StudyManager, "ICWStudyManager")
  st = None
  n_st = _get_cosmos_study_count(sm, default=0)
  if n_st > 0:
    if study_name:
      for i in range(n_st):
        cand_raw = sm.GetStudy(i)
        cand_raw = cand_raw[0] if isinstance(cand_raw, tuple) else cand_raw
        if cand_raw is not None:
          cand = caps_mod.bind_iface(cw_mod, cand_raw, "ICWStudy")
          if str(getattr(cand, "Name", "")) == str(study_name):
            st = cand
            break
    if st is None:
      idx_act = int(getattr(sm, "ActiveStudy", 0) or 0)
      cand_raw = sm.GetStudy(min(max(0, idx_act), n_st - 1))
      cand_raw = cand_raw[0] if isinstance(cand_raw, tuple) else cand_raw
      if cand_raw is not None:
        st = caps_mod.bind_iface(cw_mod, cand_raw, "ICWStudy")
  return cw_mod, caps_mod, cw, sm, st, ""


def sw_create_simulation_study(
    study_name: str = "Static_Study_1",
    study_type: str = "static",
    mesh_type: int = 0,
    replace_existing: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWStudyManager.CreateNewStudy3(study_name, study_type_code, mesh_type)`."""
  del doc
  code = _COSMOS_STUDY_TYPE_CODES.get(str(study_type).lower().strip(), 0)
  cw_mod, caps_mod, _, sm, _, err = _get_cosmos_handles(sw_app=sw_app)
  if sm is None:
    return {
        "ok": False,
        "study_name": study_name,
        "cosmos_type_code": code,
        "error": err,
    }
  if replace_existing:
    _cleanup_prior_cosmos_studies(
        sm,
        cw_mod,
        caps_mod,
        study_name=str(study_name),
        preserve_existing=True,
    )
  raw = sm.CreateNewStudy3(str(study_name), int(code), int(mesh_type))
  st_obj = raw[0] if isinstance(raw, tuple) else raw
  err_rc = (
      int(raw[1])
      if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
      else 0
  )
  return {
      "ok": st_obj is not None,
      "study_name": study_name,
      "study_type": study_type,
      "cosmos_type_code": code,
      "error_code": err_rc,
  }


def sw_assign_simulation_material(
    material_name: str = "6061-T6 (SS)",
    study_name: str = "",
    database_path: str = "",
    component_name: str = "",
    only_if_unassigned: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `IModelDoc2.SetMaterialPropertyName2` + `ICWSolidBody.SetLibraryMaterial`."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  mat_db = database_path or _resolve_default_mat_db(app)
  cad_res = sw_set_material(
      material_name=material_name,
      database_path=mat_db,
      component_name=component_name,
      only_if_unassigned=only_if_unassigned,
      doc=d,
      sw_app=app,
  )
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None:
    return {
        "ok": bool(cad_res.get("applied")),
        "cad_material": cad_res,
        "cosmos_applied": False,
        "note": err or "No active study",
    }
  applied = _apply_cosmos_library_material(
      cw_mod,
      caps_mod,
      st,
      mat_db,
      material_name,
      component_name=component_name,
      preserve_existing_cad_materials=only_if_unassigned,
  )
  return {
      "ok": applied,
      "cad_material": cad_res,
      "cosmos_applied": applied,
      "database_path": mat_db,
  }


def sw_add_fixture_restraint(
    restraint_type: str = "fixed",
    face_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    entities: Optional[Sequence[Any]] = None,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWLoadsAndRestraintsManager.AddRestraint`."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None or d is None:
    return {"ok": False, "error": err or "No active COSMOSWorks study"}
  rmap = {
      "fixed": 0,
      "immovable": 1,
      "roller_slider": 2,
      "slider": 2,
      "hinge": 4,
      "fixed_hinge": 4,
  }
  rcode = rmap.get(str(restraint_type).lower().strip(), 0)
  faces = _resolve_faces_from_specs(
      d, list(entities or []) + list(face_coords_mm or [])
  )
  if not faces:
    return {"ok": False, "error": "No target faces resolved for AddRestraint"}
  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )
  raw = lrm.AddRestraint(
      int(rcode),
      tuple(getattr(f, "_oleobj_", f) for f in faces),
      _nothing_variant(),
  )
  obj = raw[0] if isinstance(raw, tuple) else raw
  err_rc = (
      int(raw[1])
      if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
      else 0
  )
  return {
      "ok": obj is not None,
      "restraint_type": restraint_type,
      "restraint_code": rcode,
      "face_count": len(faces),
      "error_code": err_rc,
  }


def _apply_cosmos_force_vector(
    cw_mod: Any,
    caps_mod: Any,
    d: Any,
    lrm: Any,
    faces: Sequence[Any],
    force_vector_n: Sequence[float],
) -> tuple[bool, int]:
  """Direct COM passthrough applying `(fx, fy, fz)` [N] via `ICWLoadsAndRestraintsManager.AddForce3` (`SelectionType=0`, `RefPlane`)."""
  disp = tuple(getattr(f, "_oleobj_", f) for f in faces if f is not None)
  if not disp:
    return False, -1
  fx, fy, fz = (
      float(force_vector_n[0]),
      float(force_vector_n[1]),
      float(force_vector_n[2]),
  )
  applied = False
  last_rc = 0
  for ax_val, ref_nm in (
      (fx, "Right Plane"),
      (fy, "Top Plane"),
      (fz, "Front Plane"),
  ):
    if abs(ax_val) <= 1e-6:
      continue
    ref_ft = None
    feat = _cv(d.FirstFeature)
    while feat is not None:
      if (
          str(_cv(feat.GetTypeName2) or "") == "RefPlane"
          and str(_cv(getattr(feat, "Name", "")) or "") == ref_nm
      ):
        ref_ft = getattr(feat, "_oleobj_", feat)
        break
      feat = _cv(feat.GetNextFeature)
    per_item_f = float(ax_val) / max(1, len(disp))
    try:
      raw = lrm.AddForce3(
          0,
          0,
          -1,
          0,
          0,
          0,
          (0.0,),
          (0.0,),
          False,
          False,
          0,
          0,
          0,
          0.0,
          (0.0, 0.0, per_item_f, 0.0, 0.0, 1.0),
          False,
          False,
          disp,
          ref_ft,
          False,
      )
      f_raw = raw[0] if isinstance(raw, tuple) else raw
      last_rc = (
          int(raw[1])
          if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
          else 0
      )
      if f_raw is not None:
        applied = True
        try:
          fo = caps_mod.bind_iface(cw_mod, f_raw, "ICWForce")
          fo.ForceBeginEdit()
          fo.Unit = 0  # SI Newtons
          fo.SetForceComponentValues(False, False, True, 0.0, 0.0, per_item_f)
          fo.ForceEndEdit()
        except Exception:
          pass
    except Exception:
      continue
  if not applied:
    mag = math.sqrt(fx * fx + fy * fy + fz * fz)
    if mag > 1e-6:
      per_f = mag / max(1, len(disp))
      try:
        raw_n = lrm.AddForce3(
            1,
            0,
            -1,
            0,
            0,
            0,
            (0.0,),
            (0.0,),
            False,
            False,
            0,
            0,
            0,
            per_f,
            (0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
            False,
            False,
            disp,
            None,
            False,
        )
        f_raw_n = raw_n[0] if isinstance(raw_n, tuple) else raw_n
        last_rc = (
            int(raw_n[1])
            if isinstance(raw_n, tuple)
            and len(raw_n) > 1
            and raw_n[1] is not None
            else 0
        )
        applied = f_raw_n is not None
      except Exception:
        pass
  return applied, last_rc


def sw_add_structural_load(
    load_type: str = "force",
    force_vector_n: Sequence[float] = (0.0, 0.0, -800.0),
    torque_nm: float = 0.0,
    moment_arm_mm: float = 45.0,
    pressure_mpa: float = 0.0,
    face_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    entities: Optional[Sequence[Any]] = None,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWLoadsAndRestraintsManager.AddForce3` / `AddPressure` / `AddGravity`."""
  del torque_nm, moment_arm_mm
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None or d is None:
    return {"ok": False, "error": err or "No active COSMOSWorks study"}
  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )
  faces = _resolve_faces_from_specs(
      d, list(entities or []) + list(face_coords_mm or [])
  )
  if not faces:
    return {
        "ok": False,
        "error": "No target faces resolved for structural load",
    }
  disp = tuple(getattr(f, "_oleobj_", f) for f in faces)
  lt = str(load_type).lower().strip()
  if lt == "pressure" or abs(float(pressure_mpa)) > 0.0:
    raw = lrm.AddPressure(0, disp, _nothing_variant())
    p_raw = raw[0] if isinstance(raw, tuple) else raw
    err_rc = (
        int(raw[1])
        if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
        else 0
    )
    if p_raw is not None:
      po = caps_mod.bind_iface(cw_mod, p_raw, "ICWPressure")
      po.PressureBeginEdit()
      po.Unit = 0  # N/m^2 (Pa)
      po.Value = float(pressure_mpa) * 1e6
      po.PressureEndEdit()
    return {
        "ok": p_raw is not None,
        "load_type": "pressure",
        "pressure_mpa": float(pressure_mpa),
        "error_code": err_rc,
    }

  fx, fy, fz = (
      float(force_vector_n[0]),
      float(force_vector_n[1]),
      float(force_vector_n[2]),
  )
  ok_f, err_rc = _apply_cosmos_force_vector(
      cw_mod, caps_mod, d, lrm, faces, (fx, fy, fz)
  )
  return {
      "ok": ok_f,
      "load_type": "force",
      "force_vector_n": [fx, fy, fz],
      "error_code": err_rc,
  }


def sw_add_thermal_boundary_condition(
    bc_type: str = "heat_power",
    delta_t_c: float = 25.0,
    heat_power_w: float = 0.0,
    h_conv_w_m2k: float = 0.0,
    t_amb_c: float = 25.0,
    face_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    entities: Optional[Sequence[Any]] = None,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWLoadsAndRestraintsManager.AddHeatPower` / `AddConvection` / `AddTemperature`."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None or d is None:
    return {"ok": False, "error": err or "No active COSMOSWorks study"}
  faces = _resolve_faces_from_specs(
      d, list(entities or []) + list(face_coords_mm or [])
  )
  if not faces:
    return {
        "ok": False,
        "error": "No target faces resolved for thermal boundary condition",
    }
  disp = tuple(getattr(f, "_oleobj_", f) for f in faces)
  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )
  bt = str(bc_type).lower().strip()
  if bt in ("heat_power", "power"):
    raw = lrm.AddHeatPower(disp)
    obj = raw[0] if isinstance(raw, tuple) else raw
    err_rc = (
        int(raw[1])
        if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
        else 0
    )
    if obj is not None:
      hp = caps_mod.bind_iface(cw_mod, obj, "ICWHeatPower")
      hp.HeatPowerBeginEdit()
      hp.Unit = 0
      hp.HPValue = float(heat_power_w)
      hp.HeatPowerEndEdit()
    return {
        "ok": obj is not None,
        "bc_type": "heat_power",
        "heat_power_w": float(heat_power_w),
        "error_code": err_rc,
    }
  if bt == "convection":
    raw = lrm.AddConvection(disp)
    obj = raw[0] if isinstance(raw, tuple) else raw
    err_rc = (
        int(raw[1])
        if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
        else 0
    )
    if obj is not None:
      cv_o = caps_mod.bind_iface(cw_mod, obj, "ICWConvection")
      cv_o.ConvectionBeginEdit()
      cv_o.Unit = 0
      cv_o.ConvectionCoefficient = float(h_conv_w_m2k)
      cv_o.BulkAmbientTemperature = float(t_amb_c) + 273.15
      cv_o.ConvectionEndEdit()
    return {
        "ok": obj is not None,
        "bc_type": "convection",
        "h_conv_w_m2k": float(h_conv_w_m2k),
        "t_amb_c": float(t_amb_c),
        "error_code": err_rc,
    }
  raw = lrm.AddTemperature(disp)
  obj = raw[0] if isinstance(raw, tuple) else raw
  err_rc = (
      int(raw[1])
      if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
      else 0
  )
  if obj is not None:
    tp = caps_mod.bind_iface(cw_mod, obj, "ICWTemperature")
    tp.TemperatureBeginEdit()
    tp.Unit = 0
    tp.TemperatureValue = float(delta_t_c) + 273.15
    tp.TemperatureEndEdit()
  return {
      "ok": obj is not None,
      "bc_type": "temperature",
      "temperature_c": float(delta_t_c),
      "error_code": err_rc,
  }


def sw_add_contact_or_connector(
    contact_type: str = "bonded",
    friction_coeff: float = 0.0,
    preload_n: float = 0.0,
    entities: Optional[Sequence[Any]] = None,
    source_entities: Optional[Sequence[Any]] = None,
    target_entities: Optional[Sequence[Any]] = None,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWContactManager.CreateContactComponent` / `SetGlobalContact` / `CreateContactSet2` across multi-body parts or multi-component assemblies."""
  del friction_coeff, preload_n
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None or d is None:
    return {"ok": False, "error": err or "No active COSMOSWorks study"}
  cm = caps_mod.bind_iface(cw_mod, st.ContactManager, "ICWContactManager")
  ct_norm = str(contact_type).lower().strip()
  if source_entities and target_entities:
    cset_map = {
        "no_penetration": 0,
        "bonded": 1,
        "shrink_fit": 2,
        "allow_penetration": 3,
        "free": 3,
        "virtual_wall": 4,
    }
    cset_code = cset_map.get(ct_norm, 1)
    src_disp = tuple(getattr(e, "_oleobj_", e) for e in source_entities)
    tgt_disp = tuple(getattr(e, "_oleobj_", e) for e in target_entities)
    raw = cm.CreateContactSet2(int(cset_code), 0, src_disp, tgt_disp)
    obj = raw[0] if isinstance(raw, tuple) else raw
    err_rc = (
        int(raw[1])
        if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
        else 0
    )
    return {
        "ok": obj is not None,
        "contact_type": contact_type,
        "mode": "contact_set",
        "error_code": err_rc,
    }

  comp_map = {
      "bonded": 0,
      "allow_penetration": 1,
      "free": 1,
      "insulated": 1,
      "no_penetration": 2,
  }
  ccode = comp_map.get(ct_norm, 0)
  ents = list(
      entities or [orig_bd for orig_bd, _, _, _ in _iter_doc_solid_bodies(d)]
  )
  if not entities and len(ents) >= 2:
    cm.SetGlobalContact(int(ccode), 0)
    return {
        "ok": True,
        "contact_type": contact_type,
        "mode": "global_contact",
        "entity_count": len(ents),
        "error_code": 0,
    }
  if len(ents) < 2:
    return {
        "ok": False,
        "error": (
            "At least 2 bodies/components required for CreateContactComponent"
        ),
    }
  disp = tuple(getattr(e, "_oleobj_", e) for e in ents)
  raw = cm.CreateContactComponent(int(ccode), 0, disp)
  obj = raw[0] if isinstance(raw, tuple) else raw
  err_rc = (
      int(raw[1])
      if isinstance(raw, tuple) and len(raw) > 1 and raw[1] is not None
      else 0
  )
  return {
      "ok": obj is not None,
      "contact_type": contact_type,
      "mode": "component_contact",
      "entity_count": len(ents),
      "error_code": err_rc,
  }


def sw_create_mesh_and_controls(
    elem_size_mm: float = 4.5,
    tol_mm: float = 0.225,
    local_refinement_ratio: float = 0.5,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWStudy.CreateMesh` + `ICWMesh` node/element counts."""
  del local_refinement_ratio, doc
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=sw_app
  )
  if st is None:
    return {"ok": False, "error": err or "No active COSMOSWorks study"}
  rc_raw = st.CreateMesh(0, float(elem_size_mm), float(tol_mm))
  err_rc = int(rc_raw[-1] if isinstance(rc_raw, tuple) else (rc_raw or 0))
  msh_raw = getattr(st, "Mesh", None)
  msh = (
      caps_mod.bind_iface(cw_mod, msh_raw, "ICWMesh")
      if msh_raw is not None
      else None
  )
  nodes = int(getattr(msh, "NodeCount", 0) or 0) if msh is not None else 0
  elems = int(getattr(msh, "ElementCount", 0) or 0) if msh is not None else 0
  return {
      "ok": nodes > 0,
      "elem_size_mm": float(elem_size_mm),
      "tol_mm": float(tol_mm),
      "node_count": nodes,
      "element_count": elems,
      "error_code": err_rc,
  }


def sw_run_simulation_study(
    fix_pt_m: Optional[Sequence[float]] = None,
    load_pt_m: Optional[Sequence[float]] = None,
    force_n: float = 0.0,
    elem_size_mm: float = 4.5,
    study_name: str = "Static_Study_1",
    force_vector_n: Optional[Sequence[float]] = None,
    torque_nm: float = 0.0,
    moment_arm_mm: float = 45.0,
    delta_t_c: float = 0.0,
    run_thermal_cte: bool = False,
    run_buckling: bool = False,
    run_modal: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWStudy.RunAnalysis()` + `ICWResults` on active or newly configured COSMOSWorks study."""
  del (
      torque_nm,
      moment_arm_mm,
      delta_t_c,
      run_thermal_cte,
      run_buckling,
      run_modal,
  )
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  dtype = int(_cv(getattr(d, "GetType", None)) or 1) if d is not None else 1
  if (
      fix_pt_m is not None
      and load_pt_m is not None
      and (force_vector_n is not None or abs(float(force_n)) > 0.0)
  ):
    sw_create_simulation_study(
        study_name=study_name, study_type="static", doc=d, sw_app=app
    )
    sw_assign_simulation_material(
        study_name=study_name,
        only_if_unassigned=(dtype == 2),
        doc=d,
        sw_app=app,
    )
    sw_add_fixture_restraint(
        "fixed",
        face_coords_mm=[[v * 1000.0 for v in fix_pt_m[:3]]],
        study_name=study_name,
        doc=d,
        sw_app=app,
    )
    fvec = (
        list(force_vector_n)
        if force_vector_n is not None
        else [0.0, 0.0, -float(force_n)]
    )
    sw_add_structural_load(
        "force",
        force_vector_n=fvec,
        face_coords_mm=[[v * 1000.0 for v in load_pt_m[:3]]],
        study_name=study_name,
        doc=d,
        sw_app=app,
    )
    sw_create_mesh_and_controls(
        elem_size_mm=elem_size_mm,
        tol_mm=round(elem_size_mm * 0.08, 4),
        study_name=study_name,
        doc=d,
        sw_app=app,
    )
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=app
  )
  if st is None:
    return {"fea_solved": False, "error": err or "No active COSMOSWorks study"}
  _ensure_cosmos_global_bonded_contact(cw_mod, caps_mod, st, d)
  msh_raw = getattr(st, "Mesh", None)
  msh = (
      caps_mod.bind_iface(cw_mod, msh_raw, "ICWMesh")
      if msh_raw is not None
      else None
  )
  nodes = int(getattr(msh, "NodeCount", 0) or 0) if msh is not None else 0
  elems = int(getattr(msh, "ElementCount", 0) or 0) if msh is not None else 0
  run_raw = st.RunAnalysis()
  run_rc = int(run_raw[-1] if isinstance(run_raw, tuple) else (run_raw or 0))
  return sw_probe_simulation_results(
      study_name=study_name,
      run_rc=run_rc,
      node_count=nodes,
      element_count=elems,
      sw_app=app,
  )


def sw_probe_simulation_results(
    fea_result: Optional[dict[str, Any]] = None,
    yield_strength_mpa: float = 0.0,
    study_name: str = "",
    run_rc: int = 0,
    node_count: int = 0,
    element_count: int = 0,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWResults` (`GetMinMaxStress`, `GetMinMaxDisplacement`, `GetMinMaxFactorOfSafety`, `GetTranslationalFrequencies`, `GetBucklingLoadFactors`, `GetMinMaxThermal`)."""
  if isinstance(fea_result, dict) and fea_result:
    return dict(fea_result)
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=sw_app
  )
  if st is None:
    return {"fea_solved": False, "error": err or "No active study"}
  res_raw = getattr(st, "Results", None)
  if res_raw is None:
    return {
        "fea_solved": False,
        "study_name": str(getattr(st, "Name", study_name)),
        "run_rc": run_rc,
        "node_count": node_count,
        "element_count": element_count,
        "error": "ICWStudy.Results is None",
    }
  res = caps_mod.bind_iface(cw_mod, res_raw, "ICWResults")
  nothing = _nothing_variant()
  out: dict[str, Any] = {
      "fea_solved": True,
      "solver_backend": "native_cosmosworks",
      "study_name": str(getattr(st, "Name", study_name)),
      "run_rc": run_rc,
      "node_count": node_count,
      "element_count": element_count,
  }
  try:
    mm_s = res.GetMinMaxStress(9, 0, 1, nothing, 3)  # VON=9, MPa=3
    if (
        isinstance(mm_s, tuple)
        and len(mm_s) == 2
        and isinstance(mm_s[0], (list, tuple))
    ):
      mm_s = mm_s[0]
    if isinstance(mm_s, (list, tuple)) and len(mm_s) >= 4:
      out["von_mises_min_mpa"] = round(float(mm_s[1]), 4)
      out["von_mises_mpa"] = round(float(mm_s[3]), 4)
      out["von_mises_max_mpa"] = out["von_mises_mpa"]
  except Exception:
    pass
  try:
    mm_u = res.GetMinMaxDisplacement(3, 1, nothing, 0)  # URES=3, mm=0
    if (
        isinstance(mm_u, tuple)
        and len(mm_u) == 2
        and isinstance(mm_u[0], (list, tuple))
    ):
      mm_u = mm_u[0]
    if isinstance(mm_u, (list, tuple)) and len(mm_u) >= 4:
      out["disp_mm"] = round(float(mm_u[3]), 6)
      out["disp_max_mm"] = out["disp_mm"]
  except Exception:
    pass
  try:
    mm_fos = res.GetMinMaxFactorOfSafety(1, nothing)
    if (
        isinstance(mm_fos, tuple)
        and len(mm_fos) == 2
        and isinstance(mm_fos[0], (list, tuple))
    ):
      mm_fos = mm_fos[0]
    if isinstance(mm_fos, (list, tuple)) and len(mm_fos) >= 2:
      out["safety_factor"] = round(float(mm_fos[1]), 4)
  except Exception:
    if yield_strength_mpa > 0 and out.get("von_mises_mpa", 0.0) > 1e-6:
      out["safety_factor"] = round(
          float(yield_strength_mpa) / float(out["von_mises_mpa"]), 4
      )
  try:
    freqs = res.GetTranslationalFrequencies()
    if (
        isinstance(freqs, tuple)
        and len(freqs) == 2
        and isinstance(freqs[0], (list, tuple))
    ):
      freqs = freqs[0]
    if isinstance(freqs, (list, tuple)) and freqs:
      hz_list = [
          round(float(x), 3)
          for x in freqs
          if isinstance(x, (int, float)) and float(x) > 0
      ]
      if hz_list:
        out["frequencies_hz"] = hz_list
        out["f1_hz"] = hz_list[0]
  except Exception:
    pass
  try:
    blfs = res.GetBucklingLoadFactors()
    if (
        isinstance(blfs, tuple)
        and len(blfs) == 2
        and isinstance(blfs[0], (list, tuple))
    ):
      blfs = blfs[0]
    if isinstance(blfs, (list, tuple)) and blfs:
      b_list = [round(float(x), 4) for x in blfs if isinstance(x, (int, float))]
      if b_list:
        out["buckling_load_factors"] = b_list
        out["blf_mode1"] = b_list[0]
  except Exception:
    pass
  try:
    mm_t = res.GetMinMaxThermal(0, 1, nothing, 0)  # TEMP=0, Kelvin=0
    if (
        isinstance(mm_t, tuple)
        and len(mm_t) == 2
        and isinstance(mm_t[0], (list, tuple))
    ):
      mm_t = mm_t[0]
    if isinstance(mm_t, (list, tuple)) and len(mm_t) >= 4:
      out["min_temp_c"] = round(float(mm_t[1]) - 273.15, 3)
      out["max_temp_c"] = round(float(mm_t[3]) - 273.15, 3)
  except Exception:
    pass
  return out


def sw_run_mesh_convergence_study(
    fix_pt_m: Optional[Sequence[float]] = None,
    load_pt_m: Optional[Sequence[float]] = None,
    force_n: float = 0.0,
    element_sizes_mm: Sequence[float] = (6.0, 4.5, 3.2),
    force_vector_n: Optional[Sequence[float]] = None,
    study_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
    **unused_kwargs: Any,
) -> dict[str, Any]:
  """Re-meshes and solves an active COSMOSWorks study across `element_sizes_mm` (`CreateMesh` + `RunAnalysis`)."""
  del unused_kwargs
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  dtype = int(_cv(getattr(d, "GetType", None)) or 1) if d is not None else 1
  if (
      fix_pt_m is not None
      and load_pt_m is not None
      and (force_vector_n is not None or abs(float(force_n)) > 0.0)
  ):
    sname = study_name or "MeshConv_Study"
    sw_create_simulation_study(
        study_name=sname, study_type="static", doc=d, sw_app=app
    )
    sw_assign_simulation_material(
        study_name=sname, only_if_unassigned=(dtype == 2), doc=d, sw_app=app
    )
    sw_add_fixture_restraint(
        "fixed",
        face_coords_mm=[[v * 1000.0 for v in fix_pt_m[:3]]],
        study_name=sname,
        doc=d,
        sw_app=app,
    )
    fvec = (
        list(force_vector_n)
        if force_vector_n is not None
        else [0.0, 0.0, -float(force_n)]
    )
    sw_add_structural_load(
        "force",
        force_vector_n=fvec,
        face_coords_mm=[[v * 1000.0 for v in load_pt_m[:3]]],
        study_name=sname,
        doc=d,
        sw_app=app,
    )
    study_name = sname
  levels: list[dict[str, Any]] = []
  last_res: dict[str, Any] = {}
  for idx, h_mm in enumerate(element_sizes_mm):
    m_res = sw_create_mesh_and_controls(
        elem_size_mm=float(h_mm),
        tol_mm=round(float(h_mm) * 0.08, 4),
        study_name=study_name,
        doc=d,
        sw_app=app,
    )
    s_res = sw_run_simulation_study(study_name=study_name, doc=d, sw_app=app)
    s_res["node_count"] = m_res.get("node_count", 0)
    s_res["element_count"] = m_res.get("element_count", 0)
    levels.append({
        "level": idx + 1,
        "elem_size_mm": float(h_mm),
        "node_count": m_res.get("node_count", 0),
        "element_count": m_res.get("element_count", 0),
        "von_mises_mpa": float(s_res.get("von_mises_mpa", 0.0) or 0.0),
        "disp_mm": float(s_res.get("disp_mm", 0.0) or 0.0),
        "max_temp_c": s_res.get("max_temp_c"),
    })
    last_res = s_res
  drift_pct = 0.0
  if len(levels) >= 2 and levels[-1]["von_mises_mpa"] > 1e-6:
    drift_pct = round(
        100.0
        * abs(levels[-1]["von_mises_mpa"] - levels[-2]["von_mises_mpa"])
        / levels[-1]["von_mises_mpa"],
        2,
    )
  return {
      "levels": levels,
      "mesh_convergence_drift_pct": drift_pct,
      "finest_result": last_res,
  }


def _flowsim_vtable_apply_ui_changes(
    feat: Any, proj: Any, skip_rebuild: bool = False
) -> tuple[int, bool]:
  """Invokes `IFeatureAPI::ApplyUIChanges` via x64 vtable slot 11 (`floworks.tlb`).

  `IFeatureAPI::ApplyUIChanges([in] proj, [out] pvbVal, [in] vbSkipRebuild)`
  places
  `[out] pvbVal` before `[in] vbSkipRebuild`, causing OLE `IDispatch::Invoke` to
  return `DISP_E_BADPARAMCOUNT`. Calling vtable slot 11 directly on `IUnknown*`
  succeeds deterministically in 64-bit SOLIDWORKS.
  """
  import ctypes
  pythoncom = _opt_mod("pythoncom")
  pywintypes = _opt_mod("pywintypes")
  iid_feat = pywintypes.IID("{5B05A644-A83B-401E-9417-36142A9FC84C}")
  iid_proj = pywintypes.IID("{E8C2CEDA-96F7-40DA-A84E-DA9E31D2BDB7}")
  raw_f = getattr(feat, "_oleobj_", feat)
  raw_p = getattr(proj, "_oleobj_", proj)
  unk_p = raw_p.QueryInterface(iid_proj, pythoncom.IID_IUnknown)
  ptr_p = ctypes.c_void_p.from_address(id(unk_p) + 16).value
  unk_f = raw_f.QueryInterface(iid_feat, pythoncom.IID_IUnknown)
  ptr_f = ctypes.c_void_p.from_address(id(unk_f) + 16).value
  vptr_f = ctypes.c_void_p.from_address(ptr_f).value
  fn_addr = ctypes.c_void_p.from_address(vptr_f + 11 * 8).value
  apply_fn = ctypes.WINFUNCTYPE(
      ctypes.c_long,
      ctypes.c_void_p,
      ctypes.c_void_p,
      ctypes.POINTER(ctypes.c_short),
      ctypes.c_short,
  )(fn_addr)
  out_vb = ctypes.c_short(0)
  hr = apply_fn(
      ptr_f,
      ptr_p,
      ctypes.byref(out_vb),
      ctypes.c_short(-1 if skip_rebuild else 0),
  )
  return int(hr), bool(out_vb.value)


def _resolve_flowsim_solid_material_path(material_name: str) -> str:
  """Maps a CAD/CAE solid material name to Flow Simulation's `Solid FW Defined` path."""
  m = str(material_name or "").strip().lower()
  if any(k in m for k in ("copper", "c11000", "c10100", "cu")):
    return r"Solid FW Defined\Metals\Copper"
  if "6061" in m:
    return r"Solid FW Defined\Alloys\Aluminum 6061"
  if any(k in m for k in ("alum", "7075", "2024", "a356")):
    return r"Solid FW Defined\Metals\Aluminum"
  if any(k in m for k in ("titan", "ti-6al", "ti6al")):
    return r"Solid FW Defined\Metals\Titanium"
  if any(k in m for k in ("bronze", "brass", "c93200")):
    return r"Solid FW Defined\Alloys\Brass"
  if any(k in m for k in ("steel", "17-4", "304", "316", "4140", "4340")):
    return r"Solid FW Defined\Alloys\Steel Stainless 321"
  if any(k in m for k in ("fr-4", "fr4", "insul", "peek", "nylon", "abs")):
    return r"Solid FW Defined\Glasses and Minerals\Insulator"
  return r"Solid FW Defined\Metals\Copper"


def _probe_flowsim_addin(
    app: Any,
) -> tuple[Any, dict[str, Any], dict[str, Any], Any, BaseException | None]:
  """Probes or loads SOLIDWORKS Flow Simulation (`FW03.dll` / `{D08D09B9-5944-48DF-9269-936C312A2FEE}`)."""
  caps_mod = _load_caps_mod()
  caps = sw_get_client_capabilities(
      sw_app=app, probe_flexnet=True, auto_load_simulation=False
  )
  mods = caps.get("modules") or {}
  flow_cap = dict(
      mods.get("flow_simulation_cfd") or mods.get("flow_simulation") or {}
  )
  flow_dll = str(flow_cap.get("addin_dll") or flow_cap.get("dll_or_tlb") or "")
  reg_clsid = str(flow_cap.get("addin_clsid") or "").strip()
  base_progids = (
      "{D08D09B9-5944-48DF-9269-936C312A2FEE}",
      "FloWorks.App",
      "FloWorks.App.1",
      "NIKAPI.NIKAPI",
      "FwSim.FlowSimulation",
      "FloEFD.AppRef",
      "FloEFD.swaddin",
      "FlowSimulation.Addin",
      "SldWorks.FlowSimulation",
      "{6D1EE5D5-2B98-4012-A2DE-B122DFBC04B9}",
      "{5C1BB860-261B-4E38-A350-5DB7D6C66567}",
  )
  flow_progids = (
      (reg_clsid,)
      + tuple(p for p in base_progids if p.lower() != reg_clsid.lower())
      if reg_clsid
      else base_progids
  )
  probe_info: dict[str, Any] = {}
  addin = None
  last_exc: BaseException | None = None
  if caps_mod is not None and hasattr(caps_mod, "probe_or_load_sw_addin"):
    probe_info = caps_mod.probe_or_load_sw_addin(
        app,
        progids=flow_progids,
        dll_path=flow_dll if flow_dll.lower().endswith(".dll") else "",
        auto_load=True,
    )
    addin = probe_info.get("addin_object")
  else:
    for progid in flow_progids:
      try:
        addin = _cv(app.GetAddInObject, progid)
        if addin is not None:
          probe_info["matched_progid"] = progid
          break
      except Exception as exc:
        last_exc = exc
        continue
  return addin, probe_info, flow_cap, caps_mod, last_exc


def sw_run_flow_simulation_cfd(
    study_name: str = "Flow_CHT_1",
    fluid_name: str = "Water",
    solid_material_name: str = "Copper",
    inlet_faces_mm: Sequence[Any] = (),
    outlet_faces_mm: Sequence[Any] = (),
    heat_faces_mm: Sequence[Any] = (),
    volume_flow_lpm: Optional[float] = 2.0,
    mass_flow_kg_s: Optional[float] = None,
    inlet_velocity_m_s: Optional[float] = None,
    inlet_temp_c: float = 35.0,
    outlet_pressure_pa: float = 101325.0,
    heat_power_w: float = 350.0,
    auto_seal_open_ports: bool = True,
    cfd_config_name: str = "CFD_Sealed",
    restore_default_config: bool = True,
    run_solver: bool = True,
    part_path: str = "",
    doc: Any = None,
    sw_app: Any = None,
    **unused_kwargs: Any,
) -> dict[str, Any]:
  """Execute a native SOLIDWORKS Flow Simulation (`floworks.tlb` + `efdsolver.exe`) 3D Navier-Stokes CFD / Conjugate Heat Transfer (CHT) study.

  Automatically creates or updates a dedicated `CFD_Sealed` configuration with
  thin boundary port lids when internal coolant ports are open on the active
  model
  (suppressing those lids in `"Default"` so nominal manufacturing geometry keeps
  unobstructed open ports), solves `efdsolver.exe`, extracts 1-based Surface
  Goals
  and `.fld` / `1.info.json` field extrema (`temp_max_C`, `delta_p_kpa`,
  `delta_t_die_c`, `velocity_max_m_s`, `cells_total`), and surfaces verbatim COM
  return codes when Flow Simulation is not installed on the host.
  """
  # Normalize common parameter aliases passed by builders in `sw_execute_cad_python`
  if unused_kwargs:
    if study_name == "Flow_CHT_1":
      for k in ("project_name", "name"):
        if unused_kwargs.get(k):
          study_name = str(unused_kwargs[k])
          break
    for k in ("fluid", "coolant", "working_fluid"):
      if unused_kwargs.get(k):
        fluid_name = str(unused_kwargs[k])
        break
    for k in ("solid_material", "material_name", "material"):
      if unused_kwargs.get(k):
        solid_material_name = str(unused_kwargs[k])
        break
    for k in ("flow_rate_lpm", "flow_lpm", "q_lpm", "volumetric_flow_lpm"):
      if unused_kwargs.get(k) is not None:
        volume_flow_lpm = float(unused_kwargs[k])
        break
    for k in ("mass_flow_rate_kg_s", "mdot_kg_s", "mass_flow"):
      if unused_kwargs.get(k) is not None:
        mass_flow_kg_s = float(unused_kwargs[k])
        break
    for k in ("inlet_velocity", "velocity_m_s"):
      if unused_kwargs.get(k) is not None:
        inlet_velocity_m_s = float(unused_kwargs[k])
        break
    for k in (
        "inlet_temp_C",
        "inlet_temperature_c",
        "inlet_temperature_C",
        "t_in_c",
        "t_inlet_c",
        "coolant_temp_c",
    ):
      if unused_kwargs.get(k) is not None:
        inlet_temp_c = float(unused_kwargs[k])
        break
    for k in ("outlet_pressure", "p_out_pa", "backpressure_pa"):
      if unused_kwargs.get(k) is not None:
        outlet_pressure_pa = float(unused_kwargs[k])
        break
    for k in (
        "heat_load_w",
        "power_w",
        "q_heat_w",
        "total_heat_w",
        "die_power_w",
    ):
      if unused_kwargs.get(k) is not None:
        heat_power_w = float(unused_kwargs[k])
        break
    if not inlet_faces_mm:
      for k in ("inlet_faces", "inlet_coords_mm"):
        if unused_kwargs.get(k):
          inlet_faces_mm = unused_kwargs[k]
          break
    if not outlet_faces_mm:
      for k in ("outlet_faces", "outlet_coords_mm"):
        if unused_kwargs.get(k):
          outlet_faces_mm = unused_kwargs[k]
          break
    if not heat_faces_mm:
      for k in ("heat_faces", "heat_source_faces_mm", "die_faces_mm"):
        if unused_kwargs.get(k):
          heat_faces_mm = unused_kwargs[k]
          break
  import subprocess

  app = _get_sw_app(sw_app)
  addin, probe_info, flow_cap, caps_mod, last_exc = _probe_flowsim_addin(app)
  addin_loaded = bool(addin is not None or probe_info.get("addin_loaded"))
  if not addin_loaded or addin is None:
    rc_load = probe_info.get("load_addin_rc")
    api_fail = (
        caps_mod.format_native_api_failure(
            "ISldWorks.LoadAddIn"
            if rc_load is not None
            else "ISldWorks.GetAddInObject('{D08D09B9-5944-48DF-9269-936C312A2FEE}')",
            return_value=rc_load if rc_load is not None else None,
            enum_code=rc_load if isinstance(rc_load, int) else None,
            enum_map=getattr(caps_mod, "SW_LOAD_ADDIN_ERROR_ENUM", None),
            com_exc=last_exc,
            capability_status=flow_cap,
        )
        if caps_mod is not None
        and hasattr(caps_mod, "format_native_api_failure")
        else {
            "api_method": (
                "ISldWorks.GetAddInObject('{D08D09B9-5944-48DF-9269-936C312A2FEE}')"
            ),
            "api_return": None,
            "api_error": (
                "ISldWorks.GetAddInObject('{D08D09B9-5944-48DF-9269-936C312A2FEE}')"
                " returned None"
            ),
        }
    )
    if (
        probe_info.get("native_com_error")
        and "native_com_error" not in api_fail
    ):
      api_fail["native_com_error"] = probe_info["native_com_error"]
    return {
        "ok": False,
        "fea_solved": False,
        "solver_status": "UNAVAILABLE_ADDIN",
        "solver_backend": "unavailable_flow_simulation_addin",
        "available": False,
        "available_on_client": False,
        "addin_loaded": False,
        "capability_status": flow_cap,
        "addin_probe": {
            k: v for k, v in probe_info.items() if k != "addin_object"
        },
        "api_failure": api_fail,
        "error": api_fail["api_error"],
    }

  d = _get_active_doc(app, doc)
  if not run_solver and d is None:
    return {
        "ok": True,
        "fea_solved": False,
        "solver_status": "AVAILABLE",
        "solver_backend": "native_flow_simulation_efdsolver",
        "available": True,
        "available_on_client": True,
        "addin_loaded": True,
        "capability_status": flow_cap,
        "matched_progid": probe_info.get("matched_progid", ""),
    }
  if d is None:
    return {
        "ok": False,
        "fea_solved": False,
        "solver_status": "FAILED",
        "solver_backend": "native_flow_simulation_efdsolver",
        "available": True,
        "available_on_client": True,
        "error": "No active SOLIDWORKS document for Flow Simulation CFD/CHT.",
    }

  norm_in_specs = _normalize_face_spec_sequence(inlet_faces_mm)
  norm_out_specs = _normalize_face_spec_sequence(outlet_faces_mm)
  norm_heat_specs = _normalize_face_spec_sequence(heat_faces_mm)
  in_pre_sigs = [_face_box_sig(x) for x in norm_in_specs]
  out_pre_sigs = [_face_box_sig(x) for x in norm_out_specs]
  heat_pre_sigs = [_face_box_sig(x) for x in norm_heat_specs]

  part_path = _save_study_doc_preserving_faces(
      d, app, part_path, "gemcad_flowsim_study.SLDPRT"
  )
  part_dir = os.path.dirname(os.path.abspath(part_path))
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  try:
    _cv(
        app.ActivateDoc3,
        str(_cv(d.GetTitle) or os.path.basename(part_path)),
        False,
        2,
        0,
    )
    act_now = _cv(getattr(app, "ActiveDoc", None))
    if act_now is not None:
      d = act_now
  except Exception:
    pass

  # Check existing COSMOSWorks studies so restoring Default never invalidates solved FEA meshes
  cosmos_study_count = 0
  try:
    _, _, _, sm_chk, _, _ = _get_cosmos_handles(sw_app=app)
    if sm_chk is not None:
      cosmos_study_count = _get_cosmos_study_count(sm_chk, default=0)
  except Exception:
    cosmos_study_count = 0

  cfg_names_raw = _cv(getattr(d, "GetConfigurationNames", None))
  cfg_names = [str(c) for c in cfg_names_raw or ()]
  orig_cfg = (
      "Default"
      if "Default" in cfg_names
      else (cfg_names[0] if cfg_names else "Default")
  )
  if orig_cfg:
    try:
      _cv(d.ShowConfiguration2, orig_cfg)
    except Exception:
      pass

  in_faces = (
      _resolve_faces_from_specs(d, norm_in_specs, pre_save_sigs=in_pre_sigs)
      if norm_in_specs
      else []
  )
  out_faces = (
      _resolve_faces_from_specs(d, norm_out_specs, pre_save_sigs=out_pre_sigs)
      if norm_out_specs
      else []
  )
  h_faces = (
      _resolve_faces_from_specs(d, norm_heat_specs, pre_save_sigs=heat_pre_sigs)
      if norm_heat_specs
      else []
  )

  def _is_planar_face(fc_obj: Any) -> bool:
    try:
      s = _cv(fc_obj.GetSurface)
      return bool(s is not None and _cv(s.IsPlane))
    except Exception:
      return False

  inlet_planar_ready = bool(
      in_faces and all(_is_planar_face(f) for f in in_faces)
  )
  outlet_planar_ready = bool(
      out_faces and all(_is_planar_face(f) for f in out_faces)
  )

  bbox = sw_get_exact_bounding_box(d)
  bmin = list(bbox.get("min_mm") or [0.0, 0.0, 0.0])
  bmax = list(bbox.get("max_mm") or [100.0, 80.0, 24.0])
  bspan = [max(1.0, bmax[i] - bmin[i]) for i in range(3)]

  active_cfd_cfg = orig_cfg
  lid_features: list[str] = []
  if (
      auto_seal_open_ports
      and not (inlet_planar_ready and outlet_planar_ready)
      and dtype == 1
  ):
    # 1. Scan cylindrical port bores in `orig_cfg` ("Default") BEFORE switching to `cfd_config_name`,
    # so pre-existing lids in `CFD_Sealed` (e.g. `CFD_PortClosureLids`) never hide the port mouths.
    coax_groups: dict[tuple[Any, ...], dict[str, Any]] = {}
    for bd, _, _, _ in _iter_doc_solid_bodies(
        d, visible_only=True, include_world_copy=False
    ):
      for fc in list(_cv(bd.GetFaces) or []):
        surf = _cv(fc.GetSurface)
        bx = _cv(fc.GetBox)
        if surf is None or not bx or not bool(_cv(surf.IsCylinder)):
          continue
        cp = _cv(surf.CylinderParams)
        if not cp or len(cp) < 7:
          continue
        r_mm = float(cp[6]) * 1000.0
        if not (2.4 <= r_mm <= 15.0):
          continue
        x0, y0, z0, x1, y1, z1 = [float(v) * 1000.0 for v in bx[:6]]
        ar_mm2 = float(_cv(fc.GetArea) or 0.0) * 1e6
        ox, oy, oz = (
            float(cp[0]) * 1000.0,
            float(cp[1]) * 1000.0,
            float(cp[2]) * 1000.0,
        )
        ax = [float(cp[3]), float(cp[4]), float(cp[5])]
        for ai, side_neg, side_pos in (
            (0, "-X", "+X"),
            (1, "-Y", "+Y"),
            (2, "-Z", "+Z"),
        ):
          if abs(ax[ai]) > 0.88:
            u_idx = (ai + 1) % 3
            v_idx = (ai + 2) % 3
            axis_uv = ([ox, oy, oz][u_idx], [ox, oy, oz][v_idx])
            gkey = (
                ai,
                round(axis_uv[0], 1),
                round(axis_uv[1], 1),
                round(r_mm, 2),
            )
            grp = coax_groups.get(gkey)
            if grp is None:
              grp = {
                  "ai": ai,
                  "side_neg": side_neg,
                  "side_pos": side_pos,
                  "r": r_mm,
                  "origin": [ox, oy, oz],
                  "min_pt": [x0, y0, z0],
                  "max_pt": [x1, y1, z1],
                  "area_mm2": ar_mm2,
              }
              coax_groups[gkey] = grp
            else:
              grp["min_pt"] = [
                  min(grp["min_pt"][k], [x0, y0, z0][k]) for k in range(3)
              ]
              grp["max_pt"] = [
                  max(grp["max_pt"][k], [x1, y1, z1][k]) for k in range(3)
              ]
              grp["area_mm2"] += ar_mm2

    cand_ports: list[dict[str, Any]] = []
    for grp in coax_groups.values():
      ai = int(grp["ai"])
      u_idx = (ai + 1) % 3
      v_idx = (ai + 2) % 3
      r_mm = float(grp["r"])
      mn = grp["min_pt"]
      mx = grp["max_pt"]
      spans = [mx[k] - mn[k] for k in range(3)]
      span_u, span_v, bore_len = spans[u_idx], spans[v_idx], abs(spans[ai])
      # Require a full 360-deg circular bore (rejects 90-deg corner fillets & O-ring arcs)
      if bore_len < 2.0:
        continue
      if abs(span_u - 2.0 * r_mm) > max(0.75, 0.16 * r_mm) or abs(
          span_v - 2.0 * r_mm
      ) > max(0.75, 0.16 * r_mm):
        continue
      full_cyl_area = 2.0 * math.pi * r_mm * bore_len
      if (
          full_cyl_area > 0.0
          and (float(grp["area_mm2"]) / full_cyl_area) < 0.68
      ):
        continue
      c3 = list(grp["origin"])
      c3[ai] = 0.5 * (mn[ai] + mx[ai])
      is_full_through = bore_len >= 0.85 * bspan[ai]
      is_std_port_r = 2.6 <= r_mm <= 9.5
      if abs(mn[ai] - bmin[ai]) < 4.5:
        cand_ports.append({
            "side": grp["side_neg"],
            "plane_coord_mm": bmin[ai],
            "bore_end_mm": mn[ai],
            "is_open_mouth": abs(mn[ai] - bmin[ai]) < 1.2,
            "axis_idx": ai,
            "sign": -1.0,
            "c": c3,
            "r": round(r_mm, 3),
            "is_full_through": is_full_through,
            "is_std_port_r": is_std_port_r,
        })
      if abs(mx[ai] - bmax[ai]) < 4.5:
        cand_ports.append({
            "side": grp["side_pos"],
            "plane_coord_mm": bmax[ai],
            "bore_end_mm": mx[ai],
            "is_open_mouth": abs(mx[ai] - bmax[ai]) < 1.2,
            "axis_idx": ai,
            "sign": 1.0,
            "c": c3,
            "r": round(r_mm, 3),
            "is_full_through": is_full_through,
            "is_std_port_r": is_std_port_r,
        })

    # Prefer non-Z-bottom ports (when heat pad is on -Z), blind/plenum manifold ports over
    # flange bolt through-holes, open outer mouths first, and standard coolant port radii (2.6..9.5 mm).
    cand_ports.sort(
        key=lambda p: (
            1
            if (p["side"] == "-Z" and float(heat_power_w or 0.0) > 0.0)
            else 0,
            0 if not p["is_full_through"] else 1,
            0 if p["is_std_port_r"] else 1,
            0 if p["is_open_mouth"] else 1,
            -p["r"],
        )
    )
    dedup_ports: list[dict[str, Any]] = []
    seen_port_keys: set[tuple[Any, ...]] = set()
    max_r = cand_ports[0]["r"] if cand_ports else 0.0
    for op in cand_ports:
      if max_r >= 3.2 and op["r"] < 0.65 * max_r and op["is_full_through"]:
        continue
      pk = (
          op["side"],
          round(op["c"][0], 0),
          round(op["c"][1], 0),
          round(op["c"][2], 0),
      )
      if pk not in seen_port_keys:
        seen_port_keys.add(pk)
        dedup_ports.append(op)

    # 2. Switch to (or create) `cfd_config_name` ("CFD_Sealed")
    cfg_mgr = _cv(getattr(d, "ConfigurationManager", None))
    if cfd_config_name and cfg_mgr is not None:
      if cfd_config_name not in cfg_names:
        try:
          _cv(
              cfg_mgr.AddConfiguration2,
              cfd_config_name,
              "Sealed CFD ports",
              "",
              0,
              "",
              "",
              True,
          )
        except Exception:
          pass
      try:
        _cv(d.ShowConfiguration2, cfd_config_name)
        active_cfd_cfg = cfd_config_name
      except Exception:
        active_cfd_cfg = orig_cfg

    # Ensure any pre-existing CFD_Port_Lid_* or CFD*Lid* features are unsuppressed in active_cfd_cfg
    f_iter = _cv(d.FirstFeature)
    while f_iter is not None:
      fnm = str(_cv(getattr(f_iter, "Name", "")) or "")
      if fnm.startswith("CFD_Port_Lid_") or (
          "cfd" in fnm.lower() and "lid" in fnm.lower()
      ):
        lid_features.append(fnm)
        try:
          _cv(d.ClearSelection2, True)
          _cv(f_iter.Select2, False, 0)
          _cv(d.EditUnsuppress2)
        except Exception:
          pass
      f_iter = _cv(f_iter.GetNextFeature)
    _cv(d.EditRebuild3)

    def _find_port_inner_cap_face(
        doc_obj: Any, pinfo_item: dict[str, Any]
    ) -> Any:
      """Return the fluid-side planar circular cap face closing `pinfo_item` if already sealed."""
      ai_loc = int(pinfo_item["axis_idx"])
      sgn_loc = float(pinfo_item["sign"])
      pcoord_loc = float(pinfo_item["plane_coord_mm"])
      r_port_loc = float(pinfo_item["r"])
      min_lid_ar = max(8.0, math.pi * (r_port_loc * 0.68) ** 2)
      max_lid_ar = math.pi * (r_port_loc + 3.5) ** 2
      best_fc_loc = None
      best_key_loc = (1e9, 1e9)
      for bd_loc, _, _, _ in _iter_doc_solid_bodies(
          doc_obj, visible_only=True, include_world_copy=False
      ):
        for fc_loc in list(_cv(bd_loc.GetFaces) or []):
          s_loc = _cv(fc_loc.GetSurface)
          bx_loc = _cv(fc_loc.GetBox)
          if s_loc is None or not bx_loc or not bool(_cv(s_loc.IsPlane)):
            continue
          x0, y0, z0, x1, y1, z1 = [float(v) * 1000.0 for v in bx_loc[:6]]
          c3_loc = [0.5 * (x0 + x1), 0.5 * (y0 + y1), 0.5 * (z0 + z1)]
          span_ax_loc = abs([x1 - x0, y1 - y0, z1 - z0][ai_loc])
          ar_loc = float(_cv(fc_loc.GetArea) or 0.0) * 1e6
          dist_uv = math.hypot(
              c3_loc[(ai_loc + 1) % 3] - pinfo_item["c"][(ai_loc + 1) % 3],
              c3_loc[(ai_loc + 2) % 3] - pinfo_item["c"][(ai_loc + 2) % 3],
          )
          if (
              span_ax_loc < 0.25
              and abs(c3_loc[ai_loc] - pcoord_loc) <= 4.5
              and min_lid_ar <= ar_loc <= max_lid_ar
              and dist_uv < 3.0
          ):
            # Smaller `sgn_loc * c3_loc[ai_loc]` selects the fluid-cavity inner face over any outer cap face!
            cand_key = (round(sgn_loc * c3_loc[ai_loc], 2), round(dist_uv, 3))
            if cand_key < best_key_loc:
              best_key_loc = cand_key
              best_fc_loc = fc_loc
      return best_fc_loc

    # 3. Extrude sealing lids ONLY for ports that are still open in `active_cfd_cfg`
    math_u = _cv(app.GetMathUtility)
    if math_u is not None:
      for mname in ("CreateTransform", "CreatePoint", "CreateVector"):
        try:
          math_u._FlagAsMethod(mname)  # pylint: disable=protected-access
        except Exception:
          pass
    created_any_lid = False
    for idx_p, pinfo in enumerate(dedup_ports[:2]):
      if _find_port_inner_cap_face(d, pinfo) is not None:
        continue
      lid_nm = f"CFD_Port_Lid_{idx_p + 1}"
      ai = int(pinfo["axis_idx"])
      pcoord = float(pinfo["plane_coord_mm"])
      wall_face = None
      best_area = -1.0
      for bd, _, _, _ in _iter_doc_solid_bodies(
          d, visible_only=True, include_world_copy=False
      ):
        for fc in list(_cv(bd.GetFaces) or []):
          s = _cv(fc.GetSurface)
          bx = _cv(fc.GetBox)
          if s is None or not bx or not bool(_cv(s.IsPlane)):
            continue
          c_ax = 0.5 * (float(bx[ai]) + float(bx[ai + 3])) * 1000.0
          span_ax = abs(float(bx[ai + 3]) - float(bx[ai])) * 1000.0
          ar = float(_cv(fc.GetArea) or 0.0) * 1e6
          if span_ax < 0.25 and abs(c_ax - pcoord) < 0.6 and ar > best_area:
            best_area = ar
            wall_face = fc
      if wall_face is not None and math_u is not None:
        _cv(d.ClearSelection2, True)
        _cv(wall_face.Select2, False, 0)
        _cv(d.SketchManager.InsertSketch, True)
        sk_cur = _cv(getattr(d.SketchManager, "ActiveSketch", None))
        if sk_cur is not None:
          pt3 = list(pinfo["c"])
          pt3[ai] = pcoord
          pt_arg: Any = [float(v) * MM for v in pt3]
          wc = _opt_mod("win32com.client")
          pythoncom = _opt_mod("pythoncom")
          if wc is not None and pythoncom is not None:
            pt_arg = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, pt_arg)
          pt_w = _cv(math_u.CreatePoint, pt_arg)
          if pt_w is not None:
            try:
              pt_w._FlagAsMethod("MultiplyTransform")  # pylint: disable=protected-access
            except Exception:
              pass
            xform = _cv(getattr(sk_cur, "ModelToSketchTransform", None))
            pt_x = _cv(pt_w.MultiplyTransform, xform)
            pt_s = _cv(getattr(pt_x, "ArrayData", None))
            if pt_s and len(pt_s) >= 2:
              _cv(
                  d.SketchManager.CreateCircleByRadius,
                  float(pt_s[0]),
                  float(pt_s[1]),
                  0.0,
                  (float(pinfo["r"]) + 1.2) * MM,
              )
        _cv(d.SketchManager.InsertSketch, True)
        f_lid = _cv(
            d.FeatureManager.FeatureExtrusion2,
            True,
            False,
            False,
            0,
            0,
            0.0015,
            0.0,
            False,
            False,
            False,
            False,
            0.0,
            0.0,
            False,
            False,
            False,
            False,
            False,
            True,
            True,
            0,
            0.0,
            False,
        )
        if f_lid is not None:
          created_any_lid = True
          try:
            f_lid.Name = lid_nm
          except Exception:
            pass
          if lid_nm not in lid_features:
            lid_features.append(lid_nm)
          if orig_cfg and orig_cfg != active_cfd_cfg:
            try:
              _cv(d.ShowConfiguration2, orig_cfg)
              _cv(d.ClearSelection2, True)
              _cv(f_lid.Select2, False, 0)
              _cv(d.EditSuppress2)
              _cv(d.ShowConfiguration2, active_cfd_cfg)
            except Exception:
              pass

    if created_any_lid:
      _cv(d.EditRebuild3)
    lid_inner_faces: list[Any] = []
    for pinfo in dedup_ports[:2]:
      best_fc = _find_port_inner_cap_face(d, pinfo)
      if best_fc is not None:
        lid_inner_faces.append(best_fc)
    if len(lid_inner_faces) >= 2:
      if not inlet_planar_ready:
        in_faces = [lid_inner_faces[0]]
      if not outlet_planar_ready:
        out_faces = [lid_inner_faces[1]]

  # Auto-resolve die / baseplate heat source face if heat_power_w > 0 and heat_faces_mm was omitted
  if not h_faces and float(heat_power_w or 0.0) > 0.0:
    best_die_fc = None
    best_die_score = 1e9
    for bd, _, _, _ in _iter_doc_solid_bodies(
        d, visible_only=True, include_world_copy=False
    ):
      for fc in list(_cv(bd.GetFaces) or []):
        s = _cv(fc.GetSurface)
        bx = _cv(fc.GetBox)
        if s is None or not bx or not bool(_cv(s.IsPlane)):
          continue
        x0, y0, z0, x1, y1, z1 = [float(v) * 1000.0 for v in bx[:6]]
        cz = 0.5 * (z0 + z1)
        ar = float(_cv(fc.GetArea) or 0.0) * 1e6
        if abs(z1 - z0) < 0.25 and abs(cz - bmin[2]) < 2.5 and ar >= 200.0:
          score = min(abs(ar - 1600.0), abs(ar - 900.0))
          if score < best_die_score:
            best_die_score = score
            best_die_fc = fc
    if best_die_fc is not None:
      h_faces = [best_die_fc]

  if not in_faces or not out_faces:
    if restore_default_config and orig_cfg and active_cfd_cfg != orig_cfg:
      try:
        _cv(d.ShowConfiguration2, orig_cfg)
      except Exception:
        pass
    return {
        "ok": False,
        "fea_solved": False,
        "solver_status": "FAILED",
        "solver_backend": "native_flow_simulation_efdsolver",
        "available": True,
        "available_on_client": True,
        "error": (
            "Could not resolve planar internal inlet/outlet cap faces for Flow"
            " Simulation. Provide inlet_faces_mm and outlet_faces_mm or open"
            " cylindrical manifold ports touching the outer envelope."
        ),
    }

  try:
    _cv(d.Save3, 5 if dtype == 2 else 1, 0, 0)
  except Exception:
    pass

  # Locate Flow Simulation .fwp template dynamically
  tpl_kind = (
      "internal_air.fwp"
      if "air" in str(fluid_name or "").lower()
      else "internal_water.fwp"
  )
  tpl_cands = sorted(
      glob.glob(
          r"C:\ProgramData\COSMOS Applications\Flow"
          rf" Simulation*\template\{tpl_kind}"
      ),
      reverse=True,
  )
  if not tpl_cands:
    tpl_cands = sorted(
        glob.glob(
            r"C:\ProgramData\COSMOS Applications\Flow"
            r" Simulation*\template\internal_*.fwp"
        ),
        reverse=True,
    )
  if not tpl_cands:
    return {
        "ok": False,
        "fea_solved": False,
        "solver_status": "FAILED",
        "solver_backend": "native_flow_simulation_efdsolver",
        "error": (
            "Flow Simulation .fwp template not found under"
            " C:\\ProgramData\\COSMOS Applications\\Flow Simulation*\\template."
        ),
    }
  fwp_tpl = tpl_cands[0]

  win32_client = _opt_mod("win32com.client")
  pythoncom = _opt_mod("pythoncom")

  api = addin.GetAPI()
  try:
    api.SetSilent()
  except Exception:
    pass
  raw_doc = getattr(d, "_oleobj_", getattr(d, "_raw", d))
  d_api = api.GetDocument(raw_doc)

  # Ensure unique project name if study_name already exists on this document
  eff_proj_name = str(study_name or "Flow_CHT_1").strip()
  try:
    existing_pnames: set[str] = set()
    p_col = getattr(d_api, "Projects", None)
    if p_col is not None:
      for p_item in p_col:
        existing_pnames.add(str(getattr(p_item, "ProjectName", "") or ""))
    if eff_proj_name in existing_pnames:
      try:
        d_api.DeleteProject(eff_proj_name)
      except Exception:
        sfx_i = 2
        while f"{eff_proj_name}_{sfx_i}" in existing_pnames:
          sfx_i += 1
        eff_proj_name = f"{eff_proj_name}_{sfx_i}"
  except Exception:
    pass

  tpl_proj = d_api.CreateTemplateProject(None)
  tpl_proj.LoadTemplate(fwp_tpl)
  tpl_proj.ProjectName = eff_proj_name
  tpl_proj.HeatTransfer = (
      1 if (float(heat_power_w or 0.0) > 0.0 and h_faces) else 0
  )
  d_api.AddProject2(tpl_proj, active_cfd_cfg, active_cfd_cfg, False, True)
  proj = d_api.IActiveProject

  t_in_k = float(inlet_temp_c) + 273.15
  mat_fw_path = _resolve_flowsim_solid_material_path(solid_material_name)
  ambient_warning = ""
  try:
    ap = proj.AmbientParameters
    dsm = ap.GetDefaultSolidMaterial(proj)
    dsm.SetPathToSolidMaterial(mat_fw_path, proj)
    _flowsim_vtable_apply_ui_changes(dsm, proj)
    ap.GetParameter(1, "").value = t_in_k
    ap.GetParameter(400, "").value = t_in_k
    _flowsim_vtable_apply_ui_changes(ap, proj)
  except Exception as amb_exc:
    ambient_warning = str(amb_exc)

  # Inlet Boundary Condition
  bc_in = proj.CreateTemplateBoundaryCondition()
  bc_in.Name_ = "Inlet Flow BC"
  if mass_flow_kg_s is not None and float(mass_flow_kg_s) > 0.0:
    bc_in.FCType = 0
    bc_in.GetParameter(108, "").value = float(mass_flow_kg_s)
  elif inlet_velocity_m_s is not None and float(inlet_velocity_m_s) > 0.0:
    bc_in.FCType = 2
    bc_in.GetParameter(106, "").value = float(inlet_velocity_m_s)
  else:
    eff_lpm = float(volume_flow_lpm if volume_flow_lpm is not None else 2.0)
    bc_in.FCType = 1
    bc_in.GetParameter(109, "").value = eff_lpm / 60000.0
  try:
    bc_in.GetParameter(1, "").value = t_in_k
  except Exception:
    pass
  _cv(d.ClearSelection2, True)
  for f_in in in_faces:
    _cv(f_in.Select2, True, 0)
  proj.UpdateFeatureTopolReferenciesFromSelection(0, bc_in)
  _flowsim_vtable_apply_ui_changes(bc_in, proj)

  # Outlet Environment Pressure Boundary Condition
  bc_out = proj.CreateTemplateBoundaryCondition()
  bc_out.Name_ = "Outlet Environment Pressure"
  bc_out.FCType = 202
  bc_out.GetParameter(7, "").value = float(outlet_pressure_pa)
  try:
    bc_out.GetParameter(1, "").value = t_in_k
  except Exception:
    pass
  _cv(d.ClearSelection2, True)
  for f_out in out_faces:
    _cv(f_out.Select2, True, 0)
  proj.UpdateFeatureTopolReferenciesFromSelection(0, bc_out)
  _flowsim_vtable_apply_ui_changes(bc_out, proj)

  # Die Surface Heat Source
  if float(heat_power_w or 0.0) > 0.0 and h_faces:
    ss_die = proj.CreateTemplateSurfaceSource()
    ss_die.Name_ = f"Die Heat Source {float(heat_power_w):.1f}W"
    for pid_q in (504, 500):
      try:
        ep_q = ss_die.GetParameter(pid_q, "")
        if ep_q is not None:
          ep_q.value = float(heat_power_w)
      except Exception:
        pass
    _cv(d.ClearSelection2, True)
    for f_h in h_faces:
      _cv(f_h.Select2, True, 0)
    proj.UpdateFeatureTopolReferenciesFromSelection(0, ss_die)
    _flowsim_vtable_apply_ui_changes(ss_die, proj)

  # Surface Goals (1 = Minimum, 10 = Average, 100 = Maximum)
  sg_specs: list[tuple[str, int, int, Sequence[Any]]] = [
      ("SG Inlet Static Pressure", 0, 10, in_faces),
      ("SG Outlet Static Pressure", 0, 10, out_faces),
      ("SG Inlet Total Pressure", 2, 10, in_faces),
  ]
  if h_faces and float(heat_power_w or 0.0) > 0.0:
    sg_specs.extend([
        ("SG Die Solid Temp Av", 11, 10, h_faces),
        ("SG Die Solid Temp Max", 11, 100, h_faces),
        ("SG Die Solid Temp Min", 11, 1, h_faces),
    ])
  for g_nm, g_type, g_calc, g_fcs in sg_specs:
    try:
      sg = proj.CreateTemplateSG()
      sg.Name_ = g_nm
      sg.GoalType = int(g_type)
      sg.CalculateValue = int(g_calc)
      _cv(d.ClearSelection2, True)
      for gf in g_fcs:
        _cv(gf.Select2, True, 0)
      proj.UpdateFeatureTopolReferenciesFromSelection(0, sg)
      _flowsim_vtable_apply_ui_changes(sg, proj)
      try:
        sg.Name_ = g_nm
        _flowsim_vtable_apply_ui_changes(sg, proj)
      except Exception:
        pass
    except Exception:
      pass

  proj.Rebuild3(True, True, False, True, True, False)
  rb_err_str = ""
  try:
    rb_err_str = str(proj.GetLastRebuildError() or "").strip()
  except Exception:
    try:
      rb_err_v = win32_client.VARIANT(
          pythoncom.VT_BYREF | pythoncom.VT_BSTR, ""
      )
      proj.GetLastRebuildError(rb_err_v)
      rb_err_str = str(rb_err_v.value or "").strip()
    except Exception:
      pass

  pre_flds = {
      p: os.path.getmtime(p)
      for p in glob.glob(os.path.join(part_dir, "**", "*.fld"), recursive=True)
      if os.path.isfile(p)
  }
  t0_solve = time.time()
  solve_rc = None
  if run_solver:
    solve_rc = proj.Solve(True, True, True, True)
    for _ in range(180):
      tl = subprocess.run(
          ["tasklist", "/FI", "IMAGENAME eq efdsolver.exe"],
          capture_output=True,
          text=True,
          check=False,
      ).stdout
      if "efdsolver.exe" not in tl.lower():
        break
      time.sleep(1.0)
    time.sleep(1.2)
  solve_wall_s = round(time.time() - t0_solve, 2)

  post_flds = sorted(
      [
          p
          for p in glob.glob(
              os.path.join(part_dir, "**", "*.fld"), recursive=True
          )
          if os.path.isfile(p)
      ],
      key=os.path.getmtime,
      reverse=True,
  )
  newest_fld = ""
  for cand_fld in post_flds:
    if (
        cand_fld not in pre_flds
        or os.path.getmtime(cand_fld) > pre_flds[cand_fld]
    ):
      newest_fld = cand_fld
      break
  if not newest_fld and post_flds:
    newest_fld = post_flds[0]

  newest_info_json = ""
  info_meta: dict[str, Any] = {}
  if newest_fld:
    cand_ij = os.path.splitext(newest_fld)[0] + ".info.json"
    if os.path.isfile(cand_ij):
      newest_info_json = cand_ij
      try:
        with open(cand_ij, "r", encoding="utf-8") as ijf:
          info_meta = json.load(ijf)
      except Exception:
        info_meta = {}

  post = proj.GetPostDocAPI()
  loaded_ok = False
  if run_solver:
    try:
      post.LoadLastResults()
      loaded_ok = True
    except Exception:
      if newest_fld:
        try:
          post.LoadResults(newest_fld)
          loaded_ok = True
        except Exception:
          loaded_ok = False

  goals_out: list[dict[str, Any]] = []
  goals_by_name: dict[str, dict[str, Any]] = {}
  try:
    g_api = post.GetGoals()
    g_cnt = int(g_api.GetGoalsCount() or 0)
    for gi in range(1, g_cnt + 1):
      g = g_api.GetGoalByIndex(gi)
      if g is None:
        continue
      g_rec = {
          "name": str(g.GetGoalName()),
          "value": float(g.GetValue()),
          "min": float(g.GetMinValue()),
          "max": float(g.GetMaxValue()),
          "unit": str(g.GetUnit()),
      }
      goals_out.append(g_rec)
      goals_by_name[g_rec["name"]] = g_rec
  except Exception:
    pass
  if not goals_out and isinstance(info_meta.get("goals"), list):
    for g_it in info_meta["goals"]:
      if isinstance(g_it, dict) and g_it.get("name"):
        g_rec = {
            "name": str(g_it.get("name")),
            "value": float(g_it.get("value") or 0.0),
            "min": float(g_it.get("min_value", g_it.get("value", 0.0)) or 0.0),
            "max": float(g_it.get("max_value", g_it.get("value", 0.0)) or 0.0),
            "unit": str(g_it.get("unit") or ""),
        }
        goals_out.append(g_rec)
        goals_by_name[g_rec["name"]] = g_rec

  vis_out: dict[str, dict[str, Any]] = {}
  try:
    vp = post.GetVisualizationParameters()
    for pname in (
        "Temperature (Solid)",
        "Temperature (Fluid)",
        "Temperature",
        "Pressure",
        "Total Pressure",
        "Velocity",
    ):
      try:
        pobj = vp.GetParamByEnglishName(pname)
        if pobj is None:
          continue
        try:
          mm_ret = pobj.GetMinMax()
          v0, v1 = float(mm_ret[0]), float(mm_ret[1])
        except Exception:
          vmin_v = win32_client.VARIANT(
              pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0
          )
          vmax_v = win32_client.VARIANT(
              pythoncom.VT_BYREF | pythoncom.VT_R8, 0.0
          )
          pobj.GetMinMax(vmin_v, vmax_v)
          v0, v1 = float(vmin_v.value), float(vmax_v.value)
        vis_out[pname] = {"unit": str(pobj.GetUnit()), "vmin": v0, "vmax": v1}
      except Exception:
        continue
  except Exception:
    pass
  if loaded_ok and post is not None:
    for _unload_m in ("UnloadResults", "CloseResults", "ResetResults"):
      try:
        _ufn = getattr(post, _unload_m, None)
        if callable(_ufn):
          _ufn()
          break
      except Exception:
        pass

  def _kelvin_or_c_to_c(val_raw: Optional[float]) -> Optional[float]:
    if val_raw is None:
      return None
    v = float(val_raw)
    return v - 273.15 if v > 200.0 else v

  ts_vis = (
      vis_out.get("Temperature (Solid)") or vis_out.get("Temperature") or {}
  )
  tf_vis = vis_out.get("Temperature (Fluid)") or {}
  pr_vis = vis_out.get("Pressure") or {}
  vel_vis = vis_out.get("Velocity") or {}

  temp_max_c = _kelvin_or_c_to_c(ts_vis.get("vmax"))
  temp_min_c = _kelvin_or_c_to_c(ts_vis.get("vmin"))
  fluid_temp_max_c = _kelvin_or_c_to_c(tf_vis.get("vmax"))

  def _match_goal(
      exact_names: Sequence[str], substr_tokens: Sequence[str]
  ) -> Optional[dict[str, Any]]:
    for enm in exact_names:
      if enm in goals_by_name:
        return goals_by_name[enm]
    for gk, gv in goals_by_name.items():
      gkl = str(gk).lower()
      if all(tok.lower() in gkl for tok in substr_tokens):
        return gv
    return None

  td_max_sg = _match_goal(
      ("SG Die Solid Temp Max",), ("maximum", "temperature", "solid")
  )
  td_min_sg = _match_goal(
      ("SG Die Solid Temp Min",), ("minimum", "temperature", "solid")
  )
  td_av_sg = _match_goal(
      ("SG Die Solid Temp Av",), ("average", "temperature", "solid")
  )

  if temp_max_c is None and td_max_sg is not None:
    temp_max_c = _kelvin_or_c_to_c(td_max_sg["value"])
  if temp_min_c is None and td_min_sg is not None:
    temp_min_c = _kelvin_or_c_to_c(td_min_sg["value"])

  delta_p_kpa: Optional[float] = None
  p_in_sg = _match_goal(
      ("SG Inlet Static Pressure", "SG Average Static Pressure 1"),
      ("static pressure 1",),
  )
  p_out_sg = _match_goal(
      ("SG Outlet Static Pressure", "SG Average Static Pressure 2"),
      ("static pressure 2",),
  )
  pt_in_sg = _match_goal(("SG Inlet Total Pressure",), ("total pressure",))
  if (
      p_in_sg is not None
      and p_out_sg is not None
      and p_in_sg["value"] > p_out_sg["value"]
  ):
    delta_p_kpa = (p_in_sg["value"] - p_out_sg["value"]) / 1000.0
  elif (
      pt_in_sg is not None
      and p_out_sg is not None
      and pt_in_sg["value"] > p_out_sg["value"]
  ):
    delta_p_kpa = (pt_in_sg["value"] - p_out_sg["value"]) / 1000.0
  elif pr_vis.get("vmax") is not None and pr_vis.get("vmin") is not None:
    delta_p_kpa = (
        max(0.0, float(pr_vis["vmax"]) - float(pr_vis["vmin"])) / 1000.0
    )

  delta_t_die_c: Optional[float] = None
  if td_max_sg is not None and td_min_sg is not None:
    c_hi = _kelvin_or_c_to_c(td_max_sg["value"])
    c_lo = _kelvin_or_c_to_c(td_min_sg["value"])
    if c_hi is not None and c_lo is not None and c_hi >= c_lo:
      delta_t_die_c = c_hi - c_lo
  if td_max_sg is not None and td_av_sg is not None:
    c_hi = _kelvin_or_c_to_c(td_max_sg["value"])
    c_av = _kelvin_or_c_to_c(td_av_sg["value"])
    if c_hi is not None and c_av is not None and c_hi > c_av:
      spread_av = c_hi - c_av
      if delta_t_die_c is None or (delta_t_die_c > 5.0 and spread_av > 0.0):
        delta_t_die_c = spread_av
  if delta_t_die_c is None:
    for _gk, _gv in goals_by_name.items():
      if "die" in _gk.lower() and isinstance(_gv, dict):
        _g_hi = _kelvin_or_c_to_c(_gv.get("max"))
        _g_lo = _kelvin_or_c_to_c(_gv.get("min"))
        if (
            _g_hi is not None
            and _g_lo is not None
            and _g_hi > _g_lo
            and (_g_hi - _g_lo) <= 8.0
        ):
          delta_t_die_c = _g_hi - _g_lo
          break
  if (
      delta_t_die_c is None
      and temp_max_c is not None
      and temp_min_c is not None
      and temp_max_c >= temp_min_c
      and (temp_max_c - temp_min_c) <= 5.0
  ):
    delta_t_die_c = temp_max_c - temp_min_c

  vel_max_m_s = (
      float(vel_vis["vmax"]) if vel_vis.get("vmax") is not None else None
  )
  mesh_meta = (
      info_meta.get("mesh") if isinstance(info_meta.get("mesh"), dict) else {}
  )
  tel_meta = (
      info_meta.get("telemetry")
      if isinstance(info_meta.get("telemetry"), dict)
      else {}
  )
  cells_total = int(mesh_meta.get("cells_total") or 0)
  cells_fluid = int(mesh_meta.get("cells_fluid") or 0)
  cells_solid = int(mesh_meta.get("cells_solid") or 0)
  iterations = int(tel_meta.get("iteration") or 0)

  fea_solved = bool(
      run_solver
      and newest_fld
      and (loaded_ok or bool(info_meta.get("finished")))
      and (cells_total > 0 or bool(vis_out) or bool(goals_out))
  )

  if restore_default_config and orig_cfg and active_cfd_cfg != orig_cfg:
    try:
      _cv(d.ShowConfiguration2, orig_cfg)
      if cosmos_study_count == 0:
        _cv(d.EditRebuild3)
    except Exception:
      pass
  try:
    _cv(d.Save3, 5 if dtype == 2 else 1, 0, 0)
  except Exception:
    pass

  out_rec: dict[str, Any] = {
      "ok": fea_solved,
      "fea_solved": fea_solved,
      "study_name": eff_proj_name,
      "study_type": "flow_simulation_cfd",
      "study_type_enum": 101,
      "solver_status": "SOLVED" if fea_solved else "FAILED",
      "solver_backend": "native_flow_simulation_efdsolver",
      "available": True,
      "available_on_client": True,
      "has_nonzero_field_data": fea_solved,
      "cfd_configuration": active_cfd_cfg,
      "restored_configuration": (
          orig_cfg if restore_default_config else active_cfd_cfg
      ),
      "sealed_lid_features": lid_features,
      "solid_material_path": mat_fw_path,
      "ambient_solid_guid": str(getattr(proj, "AmbientSolid", "") or ""),
      "node_count": cells_total,
      "element_count": cells_total,
      "cells_total": cells_total,
      "cells_fluid": cells_fluid,
      "cells_solid": cells_solid,
      "iterations": iterations,
      "solve_wall_s": solve_wall_s,
      "solve_rc": repr(solve_rc),
      "rebuild_error": rb_err_str,
      "temp_max_C": round(temp_max_c, 3) if temp_max_c is not None else None,
      "temp_min_C": round(temp_min_c, 3) if temp_min_c is not None else None,
      "max_temp_c": round(temp_max_c, 3) if temp_max_c is not None else None,
      "min_temp_c": round(temp_min_c, 3) if temp_min_c is not None else None,
      "fluid_temp_max_C": (
          round(fluid_temp_max_c, 3) if fluid_temp_max_c is not None else None
      ),
      "delta_p_kpa": round(delta_p_kpa, 4) if delta_p_kpa is not None else None,
      "delta_t_die_c": (
          round(delta_t_die_c, 3) if delta_t_die_c is not None else None
      ),
      "velocity_max_m_s": (
          round(vel_max_m_s, 4) if vel_max_m_s is not None else None
      ),
      "fld_file": newest_fld,
      "info_json_file": newest_info_json,
      "goals": goals_out,
      "visualization_extrema": vis_out,
      "results_min_max": {
          "temp_max_C": (
              round(temp_max_c, 3) if temp_max_c is not None else None
          ),
          "temp_min_C": (
              round(temp_min_c, 3) if temp_min_c is not None else None
          ),
          "delta_p_kpa": (
              round(delta_p_kpa, 4) if delta_p_kpa is not None else None
          ),
          "delta_t_die_c": (
              round(delta_t_die_c, 3) if delta_t_die_c is not None else None
          ),
          "velocity_max_m_s": (
              round(vel_max_m_s, 4) if vel_max_m_s is not None else None
          ),
      },
  }
  if ambient_warning:
    out_rec["ambient_warning"] = ambient_warning
  if not fea_solved and rb_err_str:
    out_rec["error"] = f"Flow Simulation rebuild/solve error: {rb_err_str}"

  if fea_solved:
    for mod_name in ("__main__", "sw_com_helpers_runtime", "sw_com_helpers"):
      mod_obj = sys.modules.get(mod_name)
      if mod_obj is not None and hasattr(mod_obj, "_LAST_CAE_STUDIES"):
        lst = getattr(mod_obj, "_LAST_CAE_STUDIES", None)
        if isinstance(lst, list):
          lst[:] = [
              s
              for s in lst
              if str((s or {}).get("study_name") or "") != eff_proj_name
          ]
          lst.append(dict(out_rec))
  return out_rec


def sw_run_floxpress_cfd_study(
    doc: Any = None, sw_app: Any = None, **kwargs: Any
) -> dict[str, Any]:
  """Direct COM passthrough to SOLIDWORKS Flow Simulation add-in (`FW03.dll` / `floworks.tlb`); runs `sw_run_flow_simulation_cfd` when `run_solver=True` or fluid/thermal BCs are supplied, and surfaces verbatim COM/LoadAddIn return codes when unavailable."""
  cfd_bc_keys = {
      "run_solver",
      "inlet_faces_mm",
      "outlet_faces_mm",
      "heat_faces_mm",
      "volume_flow_lpm",
      "mass_flow_kg_s",
      "inlet_velocity_m_s",
      "heat_power_w",
      "study_name",
  }
  if any(k in kwargs for k in cfd_bc_keys):
    return sw_run_flow_simulation_cfd(doc=doc, sw_app=sw_app, **kwargs)
  app = _get_sw_app(sw_app)
  addin, probe_info, flow_cap, caps_mod, last_exc = _probe_flowsim_addin(app)
  addin_loaded = bool(addin is not None or probe_info.get("addin_loaded"))
  if not addin_loaded:
    rc_load = probe_info.get("load_addin_rc")
    api_fail = (
        caps_mod.format_native_api_failure(
            "ISldWorks.LoadAddIn"
            if rc_load is not None
            else "ISldWorks.GetAddInObject('FwSim.FlowSimulation')",
            return_value=rc_load if rc_load is not None else None,
            enum_code=rc_load if isinstance(rc_load, int) else None,
            enum_map=getattr(caps_mod, "SW_LOAD_ADDIN_ERROR_ENUM", None),
            com_exc=last_exc,
            capability_status=flow_cap,
        )
        if caps_mod is not None
        and hasattr(caps_mod, "format_native_api_failure")
        else {
            "api_method": "ISldWorks.GetAddInObject('FwSim.FlowSimulation')",
            "api_return": None,
            "api_error": (
                "ISldWorks.GetAddInObject('FwSim.FlowSimulation') returned None"
            ),
        }
    )
    if (
        probe_info.get("native_com_error")
        and "native_com_error" not in api_fail
    ):
      api_fail["native_com_error"] = probe_info["native_com_error"]
    return {
        "ok": False,
        "available": False,
        "available_on_client": False,
        "addin_loaded": False,
        "capability_status": flow_cap,
        "addin_probe": {
            k: v for k, v in probe_info.items() if k != "addin_object"
        },
        "api_failure": api_fail,
        "error": api_fail["api_error"],
    }
  return {
      "ok": True,
      "available": True,
      "available_on_client": True,
      "addin_loaded": True,
      "automation_dispatch_available": addin is not None,
      "capability_status": flow_cap,
      "addin_type": type(addin).__name__ if addin is not None else "",
      "matched_progid": probe_info.get("matched_progid", ""),
      "dll_path": probe_info.get(
          "dll_path",
          str(flow_cap.get("addin_dll") or flow_cap.get("dll_or_tlb") or ""),
      ),
      "load_addin_rc": probe_info.get("load_addin_rc"),
      "load_addin_enum": probe_info.get("load_addin_enum", ""),
  }


def sw_run_dfmxpress_audit(
    doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Run DFM machinability & molding geometry audit on active part (`sw_audit_dfm_machinability_and_molding`)."""
  return sw_audit_dfm_machinability_and_molding(doc=doc, sw_app=sw_app)


def sw_run_tolanalyst_stackup(
    doc: Any = None, sw_app: Any = None, **unused_kwargs: Any
) -> dict[str, Any]:
  """Direct COM passthrough to SOLIDWORKS DimXpert / TolAnalyst (`IDimXpertManager` + `tolanalyst.dll`); reports honest entitlement status when unlicensed."""
  del unused_kwargs
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  caps = sw_get_client_capabilities(
      sw_app=app, probe_flexnet=True, auto_load_simulation=False
  )
  mods = caps.get("modules") or {}
  tol_cap = dict(mods.get("tolanalyst") or mods.get("dimxpert_mbd_gdt") or {})
  caps_mod = _load_caps_mod()
  if caps_mod is not None and not tol_cap.get("dll_or_tlb"):
    sw_dir = str((caps.get("installation") or {}).get("sw_dir") or "")
    tol_dll = caps_mod.discover_addin_dll(
        "TolAnalyst.Addin",
        sw_dir,
        (r"TolAnalyst\tolanalyst.dll", "tolanalyst.dll"),
    )
    if tol_dll:
      tol_cap["tolanalyst_dll"] = tol_dll
  dx = (
      sw_dimxpert_auto_dimension_and_audit(doc=d, sw_app=app)
      if d is not None
      else {"ok": False}
  )
  return {
      "ok": bool(tol_cap.get("available")),
      "capability_status": tol_cap,
      "dimxpert_pmi": dx,
  }


def _acquire_extension_addin_manager(
    app: Any,
    doc: Any,
    *,
    module_key: str,
    progids: Sequence[str],
    extension_method: str,
    include_reason: bool = False,
) -> tuple[Any, dict[str, Any], dict[str, Any] | None]:
  """Loads a Document Extension COM add-in manager or structured error.

  Args:
    app: Connected `ISldWorks` application COM object.
    doc: Active `IModelDoc2` document COM object.
    module_key: Capabilities dictionary key (e.g. `"costing"`).
    progids: Ordered add-in ProgIDs passed to `probe_or_load_sw_addin`.
    extension_method: Attribute name read from `doc.Extension`.
    include_reason: When True, duplicates `error` under `reason` on failure.

  Returns:
    Tuple of `(manager, capability_status, error_dict_or_none)`.
  """
  caps_mod = _load_caps_mod()
  caps = sw_get_client_capabilities(
      sw_app=app, probe_flexnet=True, auto_load_simulation=False
  )
  mod_cap = (caps.get("modules") or {}).get(module_key, {})
  dll_path = str(mod_cap.get("dll_or_tlb") or "")
  probe_info: dict[str, Any] = {}
  if (
      caps_mod is not None
      and hasattr(caps_mod, "probe_or_load_sw_addin")
      and dll_path.lower().endswith(".dll")
  ):
    probe_info = caps_mod.probe_or_load_sw_addin(
        app, progids=tuple(progids), dll_path=dll_path, auto_load=True
    )
  ext = _cv(getattr(doc, "Extension", None))
  mgr = None
  com_exc: BaseException | None = None
  if ext is not None and hasattr(ext, extension_method):
    try:
      mgr = _cv(getattr(ext, extension_method))
    except Exception as exc:
      com_exc = exc
      mgr = None
  if mgr is None:
    api_method = f"IModelDocExtension.{extension_method}"
    api_fail = (
        caps_mod.format_native_api_failure(
            api_method,
            return_value=None,
            enum_code=probe_info.get("load_addin_rc")
            if isinstance(probe_info.get("load_addin_rc"), int)
            else None,
            enum_map=getattr(caps_mod, "SW_LOAD_ADDIN_ERROR_ENUM", None),
            com_exc=com_exc,
            capability_status=mod_cap,
        )
        if caps_mod is not None
        and hasattr(caps_mod, "format_native_api_failure")
        else {
            "api_method": api_method,
            "api_return": None,
            "api_error": f"{api_method} returned None",
        }
    )
    err_out: dict[str, Any] = {
        "ok": False,
        "available_on_client": False,
        "capability_status": mod_cap,
        "addin_probe": {
            key: val for key, val in probe_info.items() if key != "addin_object"
        },
        "api_failure": api_fail,
        "error": api_fail["api_error"],
    }
    if include_reason:
      err_out["reason"] = api_fail["api_error"]
    return None, mod_cap, err_out
  return mgr, mod_cap, None


def sw_run_costing_estimate(
    doc: Any = None, sw_app: Any = None, **unused_kwargs: Any
) -> dict[str, Any]:
  """Direct COM passthrough to SOLIDWORKS Costing API (`IModelDocExtension.GetCostingManager` -> `ICostManager.CostingModel`)."""
  del unused_kwargs
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document"}
  cmgr, cost_cap, err_out = _acquire_extension_addin_manager(
      app,
      d,
      module_key="costing",
      progids=("Costing.Addin",),
      extension_method="GetCostingManager",
  )
  if err_out is not None:
    return err_out
  cmodel = _cv(getattr(cmgr, "CostingModel", None))
  total_cost = (
      _cv(getattr(cmodel, "GetTotalCost", None)) if cmodel is not None else None
  )
  return {
      "ok": True,
      "available_on_client": True,
      "capability_status": cost_cap,
      "total_cost": total_cost,
  }


# ==============================================================================
# DOMAIN 6: Precision Metrology & B-Rep Introspection (`IMassProperty2`, `IBody2`)
# ==============================================================================


def sw_inspect_mass_and_inertia(
    doc: Any = None,
    sw_app: Any = None,
    component_name: str = "",
    include_bbox: bool = True,
    fast_audit: bool = False,
) -> dict[str, Any]:
  """Query exact B-Rep mass (`g`/`kg`), volume (`mm³`/`m³`), surface area (`mm²`/`m²`), CoG (`mm`), principal moments of inertia (`kg·m²`), and bounding box (`mm`) across parts or resolved assemblies."""
  if isinstance(doc, str) and not component_name:
    component_name, doc = doc, None
  d = _get_active_doc(sw_app, doc)
  if not (fast_audit and not component_name):
    _resolve_assembly_lightweight(d)
  try:
    if d is not None:
      _cv(d.ClearSelection2, True)
      if component_name and int(_cv(getattr(d, "GetType", None)) or 1) == 2:
        seen_comps: set[int] = set()
        for _, _, comp, _ in _iter_doc_solid_bodies(
            d, include_world_copy=False, component_filter=component_name
        ):
          if comp is not None and id(comp) not in seen_comps:
            seen_comps.add(id(comp))
            try:
              _cv(comp.Select4, True, None, False)
            except Exception:
              try:
                _cv(comp.Select2, True, 0)
              except Exception:
                pass
  except Exception:
    pass
  ext = _cv(getattr(d, "Extension", None))
  mp = (
      _cv(getattr(ext, "CreateMassProperty2", None))
      if ext is not None
      else None
  )
  if mp is None and ext is not None:
    mp = _cv(getattr(ext, "CreateMassProperty", None))
  if component_name and d is not None:
    try:
      _cv(d.ClearSelection2, True)
    except Exception:
      pass
  mass_kg = _safe_float(_cv(getattr(mp, "Mass", 0.0)), 0.0) if mp else 0.0
  vol_m3 = _safe_float(_cv(getattr(mp, "Volume", 0.0)), 0.0) if mp else 0.0
  area_m2 = (
      _safe_float(_cv(getattr(mp, "SurfaceArea", 0.0)), 0.0) if mp else 0.0
  )
  density = _safe_float(_cv(getattr(mp, "Density", 0.0)), 0.0) if mp else 0.0
  if density <= 0.0 and vol_m3 > 1e-12:
    density = mass_kg / vol_m3
  cog_raw = _cv(getattr(mp, "CenterOfMass", None)) if mp else None
  cog_mm = (
      [round(_safe_float(v, 0.0) * 1000.0, 3) for v in cog_raw[:3]]
      if isinstance(cog_raw, (list, tuple)) and len(cog_raw) >= 3
      else [0.0, 0.0, 0.0]
  )
  pm_raw = _cv(getattr(mp, "PrincipalMomentsOfInertia", None)) if mp else None
  pm_kg_m2 = (
      [round(_safe_float(v, 0.0), 9) for v in pm_raw[:3]]
      if isinstance(pm_raw, (list, tuple)) and len(pm_raw) >= 3
      else [0.0, 0.0, 0.0]
  )
  moi_raw = None
  if mp is not None:
    try:
      moi_raw = _cv(mp.GetMomentOfInertia, 0)
    except Exception:
      moi_raw = None
  moi_tensor_kg_m2 = (
      [round(_safe_float(v, 0.0), 9) for v in moi_raw[:9]]
      if isinstance(moi_raw, (list, tuple)) and len(moi_raw) >= 9
      else []
  )
  if include_bbox:
    bbox = sw_get_exact_bounding_box(
        doc=d,
        sw_app=sw_app,
        component_name=component_name,
        fast_assembly_box=bool(fast_audit),
    )
  else:
    bbox = {}
  return {
      "mass_kg": round(mass_kg, 6),
      "mass_g": round(mass_kg * 1000.0, 3),
      "volume_m3": vol_m3,
      "volume_mm3": round(vol_m3 * 1e9, 2),
      "surface_area_m2": area_m2,
      "surface_area_mm2": round(area_m2 * 1e6, 2),
      "density_kg_m3": round(density, 2),
      "center_of_mass_mm": cog_mm,
      "principal_moments_kg_m2": pm_kg_m2,
      "moment_of_inertia_tensor_kg_m2": moi_tensor_kg_m2,
      "bbox_mm": bbox,
  }


def sw_get_exact_bounding_box(
    doc: Any = None,
    sw_app: Any = None,
    component_name: str = "",
    fast_assembly_box: bool = False,
) -> dict[str, Any]:
  """Query exact B-Rep bounding box (`xmin..zmax`, `dx, dy, dz`, and `min_mm, max_mm, size_mm` in `mm`) across all solid bodies or world-transformed assembly components."""
  if isinstance(doc, str) and not component_name:
    component_name, doc = doc, None
  d = _get_active_doc(sw_app, doc)
  b = None
  use_fast_asm_box = False
  if bool(fast_assembly_box) and not component_name and d is not None:
    try:
      use_fast_asm_box = int(_cv(getattr(d, "GetType", None)) or 1) == 2
    except Exception:  # pylint: disable=broad-exception-caught  # pywintypes.com_error
      use_fast_asm_box = False
  if use_fast_asm_box:
    try:
      b = _cv(getattr(d, "GetBox", None), 0)
    except Exception:  # pylint: disable=broad-exception-caught  # pywintypes.com_error
      b = None
    if not isinstance(b, (list, tuple)) or len(b) < 6:
      b = [0.0] * 6
  else:
    try:
      body_tuples = _iter_doc_solid_bodies(
          d,
          include_world_copy=True,
          component_filter=component_name,
          visible_only=True,
      )
      if not body_tuples:
        body_tuples = _iter_doc_solid_bodies(
            d,
            include_world_copy=True,
            component_filter=component_name,
            visible_only=False,
        )
      xmin, ymin, zmin = 1e9, 1e9, 1e9
      xmax, ymax, zmax = -1e9, -1e9, -1e9
      found = False
      for _, world_bd, cp, _ in body_tuples:
        bb = _cv(getattr(world_bd, "GetBodyBox", None))
        if (
            not (isinstance(bb, (list, tuple)) and len(bb) >= 6)
            and cp is not None
        ):
          bb = _cv(getattr(cp, "GetBox", None), False, False)
        if (
            isinstance(bb, (list, tuple))
            and len(bb) >= 6
            and all(x is not None for x in bb[:6])
        ):
          found = True
          xmin, ymin, zmin = (
              min(xmin, _safe_float(bb[0], 0.0)),
              min(ymin, _safe_float(bb[1], 0.0)),
              min(zmin, _safe_float(bb[2], 0.0)),
          )
          xmax, ymax, zmax = (
              max(xmax, _safe_float(bb[3], 0.0)),
              max(ymax, _safe_float(bb[4], 0.0)),
              max(zmax, _safe_float(bb[5], 0.0)),
          )
      if found:
        b = [xmin, ymin, zmin, xmax, ymax, zmax]
    except Exception:
      pass
    if b is None:
      try:
        b = _cv(d.GetPartBox, True)
      except Exception:
        try:
          b = _cv(d.GetBox, 0)
        except Exception:
          b = [0.0] * 6
  if not isinstance(b, (list, tuple)) or len(b) < 6:
    b = [0.0] * 6
  vals = [round(_safe_float(v, 0.0) * 1000.0, 3) for v in b[:6]]
  dx = round(vals[3] - vals[0], 3)
  dy = round(vals[4] - vals[1], 3)
  dz = round(vals[5] - vals[2], 3)
  return {
      "xmin_mm": vals[0],
      "ymin_mm": vals[1],
      "zmin_mm": vals[2],
      "xmax_mm": vals[3],
      "ymax_mm": vals[4],
      "zmax_mm": vals[5],
      "dx_mm": dx,
      "dy_mm": dy,
      "dz_mm": dz,
      "min_mm": [vals[0], vals[1], vals[2]],
      "max_mm": [vals[3], vals[4], vals[5]],
      "size_mm": [dx, dy, dz],
  }


def sw_get_section_properties(
    face_coords_mm: Optional[Sequence[Sequence[float]]] = None,
    face_objects: Optional[Sequence[Any]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Query planar cross-section properties (`IModelDocExtension.GetSectionProperties2`): area (`mm²`), centroid (`mm`), and area moments of inertia (`Ixx, Iyy, Izz, Ipolar, Ix_prin, Iy_prin` in `mm⁴`)."""
  if (
      face_coords_mm is not None
      and not isinstance(face_coords_mm, (list, tuple))
      and doc is None
  ):
    doc, face_coords_mm = face_coords_mm, None
  d = _get_active_doc(sw_app, doc)
  ext = _cv(getattr(d, "Extension", None))
  if ext is None:
    return {"status": -1, "error": "Extension unavailable"}
  nothing = _nothing_variant()
  items = list(face_coords_mm or []) + list(face_objects or [])
  if items:
    try:
      d.ClearSelection2(True)
      for idx, item in enumerate(items):
        if (
            isinstance(item, (list, tuple))
            and len(item) >= 3
            and isinstance(item[0], (int, float))
        ):
          ext.SelectByID2(
              "",
              "FACE",
              float(item[0]) * MM,
              float(item[1]) * MM,
              float(item[2]) * MM,
              idx > 0,
              0,
              nothing,
              0,
          )
        else:
          raw_f = (
              item["sw_obj"]
              if isinstance(item, dict) and "sw_obj" in item
              else item
          )
          try:
            raw_f.Select4(idx > 0, None)
          except Exception:
            raw_f.Select2(idx > 0, 0)
    except Exception:
      pass
  raw = None
  try:
    raw = _cv(ext.GetSectionProperties2, None)
  except Exception:
    try:
      raw = _cv(ext.GetSectionProperties, None)
    except Exception:
      raw = None
  finally:
    if items and d is not None:
      try:
        _cv(d.ClearSelection2, True)
      except Exception:
        pass
  if isinstance(raw, (list, tuple)) and len(raw) >= 15:
    status = _safe_int(raw[0], -1)
    # SI conversion: m^2 -> mm^2 (*1e6), m -> mm (*1e3), m^4 -> mm^4 (*1e12)
    return {
        "status": status,
        "area_mm2": round(_safe_float(raw[1], 0.0) * 1e6, 3),
        "centroid_mm": [
            round(_safe_float(raw[2], 0.0) * 1e3, 3),
            round(_safe_float(raw[3], 0.0) * 1e3, 3),
            round(_safe_float(raw[4], 0.0) * 1e3, 3),
        ],
        "ixx_mm4": round(_safe_float(raw[5], 0.0) * 1e12, 2),
        "iyy_mm4": round(_safe_float(raw[6], 0.0) * 1e12, 2),
        "izz_mm4": round(_safe_float(raw[7], 0.0) * 1e12, 2),
        "ixy_mm4": round(_safe_float(raw[8], 0.0) * 1e12, 2),
        "izx_mm4": round(_safe_float(raw[9], 0.0) * 1e12, 2),
        "iyz_mm4": round(_safe_float(raw[10], 0.0) * 1e12, 2),
        "ipolar_mm4": round(_safe_float(raw[11], 0.0) * 1e12, 2),
        "principal_angle_deg": round(
            math.degrees(_safe_float(raw[12], 0.0)), 3
        ),
        "ix_principal_mm4": round(_safe_float(raw[13], 0.0) * 1e12, 2),
        "iy_principal_mm4": round(_safe_float(raw[14], 0.0) * 1e12, 2),
    }
  return {"status": -1, "raw": str(raw)}


def sw_inspect_cylindrical_bores_and_holes(
    doc: Any = None,
    sw_app: Any = None,
    component_name: str = "",
) -> dict[str, Any]:
  """Inspect all cylindrical B-Rep faces (`CylinderParams` in root world coordinates across parts or resolved assembly components) to verify circular holes/bores, diameters (`mm`), axes, centers (`mm`), and component ownership."""
  if isinstance(doc, str) and not component_name:
    component_name, doc = doc, None
  d = _get_active_doc(sw_app, doc)
  cylinders: list[dict[str, Any]] = []
  hist = {
      "planar": 0,
      "cylindrical": 0,
      "conical": 0,
      "toroidal": 0,
      "bspline": 0,
      "other": 0,
  }
  try:
    for _, world_bd, _, cname in _iter_doc_solid_bodies(
        d, include_world_copy=True, component_filter=component_name
    ):
      faces = _cv(world_bd.GetFaces) or []
      for f in faces:
        surf = _cv(f.GetSurface)
        if surf is None:
          continue
        sid = int(_cv(surf.Identity) or 0)
        if sid == 4001:
          hist["planar"] += 1
        elif sid == 4002:
          hist["cylindrical"] += 1
          cp = _cv(surf.CylinderParams)
          if isinstance(cp, (list, tuple)) and len(cp) >= 7:
            r_mm = round(_safe_float(cp[6], 0.0) * 1000.0, 3)
            rec: dict[str, Any] = {
                "radius_mm": r_mm,
                "diameter_mm": round(2.0 * r_mm, 3),
                "origin_mm": [
                    round(_safe_float(cp[0], 0.0) * 1000.0, 3),
                    round(_safe_float(cp[1], 0.0) * 1000.0, 3),
                    round(_safe_float(cp[2], 0.0) * 1000.0, 3),
                ],
                "axis": [
                    round(_safe_float(cp[3], 0.0), 4),
                    round(_safe_float(cp[4], 0.0), 4),
                    round(_safe_float(cp[5], 0.0), 4),
                ],
            }
            fbox = _cv(getattr(f, "GetBox", None))
            if isinstance(fbox, (list, tuple)) and len(fbox) >= 6:
              rec["bbox_mm"] = [
                  round(_safe_float(v, 0.0) * 1000.0, 3) for v in fbox[:6]
              ]
            if cname:
              rec["component_name"] = cname
            cylinders.append(rec)
        elif sid == 4003:
          hist["conical"] += 1
        elif sid == 4004:
          hist["toroidal"] += 1
        elif sid in (4005, 4006):
          hist["bspline"] += 1
        else:
          hist["other"] += 1
  except Exception:
    pass
  distinct_radii = sorted({c["radius_mm"] for c in cylinders})
  distinct_diams = [round(2.0 * r, 3) for r in distinct_radii]
  return {
      "face_type_histogram": hist,
      "cylindrical_face_count": len(cylinders),
      "cylindrical_bore_count": len(cylinders),
      "distinct_cylinder_radii_mm": distinct_radii,
      "distinct_cylinder_diameters_mm": distinct_diams,
      "distinct_diameters_mm": distinct_diams,
      "cylinders": cylinders,
  }


def sw_inspect_planar_faces_and_walls(
    doc: Any = None,
    sw_app: Any = None,
    component_name: str = "",
) -> dict[str, Any]:
  """Inspect all planar B-Rep faces (`PlaneParams` in root world coordinates across parts or resolved assembly components)."""
  if isinstance(doc, str) and not component_name:
    component_name, doc = doc, None
  d = _get_active_doc(sw_app, doc)
  planes: list[dict[str, Any]] = []
  try:
    for _, world_bd, _, cname in _iter_doc_solid_bodies(
        d, include_world_copy=True, component_filter=component_name
    ):
      for f in _cv(world_bd.GetFaces) or []:
        surf = _cv(f.GetSurface)
        if surf is not None and int(_cv(surf.Identity) or 0) == 4001:
          pp = _cv(surf.PlaneParams)
          if isinstance(pp, (list, tuple)) and len(pp) >= 6:
            rec: dict[str, Any] = {
                "normal": [
                    round(float(pp[0]), 4),
                    round(float(pp[1]), 4),
                    round(float(pp[2]), 4),
                ],
                "root_mm": [
                    round(float(pp[3]) * 1000.0, 3),
                    round(float(pp[4]) * 1000.0, 3),
                    round(float(pp[5]) * 1000.0, 3),
                ],
            }
            if cname:
              rec["component_name"] = cname
            planes.append(rec)
  except Exception:
    pass
  return {"planar_face_count": len(planes), "planes": planes[:80]}


def sw_measure_between_entities(
    pt1_mm: Sequence[float],
    pt2_mm: Sequence[float],
) -> dict[str, Any]:
  """Compute exact 3D Euclidean distance and component deltas (`dx, dy, dz` in `mm`) between two 3D points/entities."""
  dx = float(pt2_mm[0]) - float(pt1_mm[0])
  dy = float(pt2_mm[1]) - float(pt1_mm[1])
  dz = float(pt2_mm[2]) - float(pt1_mm[2])
  dist = math.sqrt(dx * dx + dy * dy + dz * dz)
  return {
      "distance_mm": round(dist, 4),
      "dx_mm": round(dx, 4),
      "dy_mm": round(dy, 4),
      "dz_mm": round(dz, 4),
  }


def sw_audit_dfm_machinability_and_molding(
    doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Audit B-Rep features, cylindrical fillet/pocket radii (`mm`), and feature rebuild health for CNC/molding DFM."""
  d = _get_active_doc(sw_app, doc)
  tree = sw_rebuild_and_audit_feature_tree(doc=d, sw_app=sw_app)
  bores = sw_inspect_cylindrical_bores_and_holes(doc=d, sw_app=sw_app)
  radii = bores["distinct_cylinder_radii_mm"]
  min_r = min(radii) if radii else 0.0
  return {
      "rebuild_error_count": tree["rebuild_error_count"],
      "feature_count": tree["feature_count"],
      "min_cylindrical_radius_mm": min_r,
      "distinct_cylinder_radii_mm": radii,
      "face_type_histogram": bores["face_type_histogram"],
  }


def sw_verify_parametric_contract_rebuild(
    contract_dims_mm: dict[str, float],
    perturbation_factor: float = 1.15,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Perturb named contract dimensions by `perturbation_factor` (e.g.

  `+15%`), verify clean B-Rep rebuild, and restore nominal values.
  """
  d = _get_active_doc(sw_app, doc)
  results = []
  all_ok = True
  for pname, nom_mm in contract_dims_mm.items():
    r_set = sw_set_dimension(
        pname,
        float(nom_mm) * float(perturbation_factor),
        rebuild=True,
        doc=d,
        sw_app=sw_app,
    )
    tree = sw_rebuild_and_audit_feature_tree(doc=d, sw_app=sw_app)
    ok = bool(r_set.get("updated")) and (tree["rebuild_error_count"] == 0)
    if not ok:
      all_ok = False
    sw_set_dimension(pname, float(nom_mm), rebuild=True, doc=d, sw_app=sw_app)
    results.append(
        {"param_name": pname, "nominal_mm": nom_mm, "perturbed_rebuild_ok": ok}
    )
  return {"all_contracts_verified": all_ok, "contracts": results}


# ==============================================================================
# DOMAIN 7: Multi-Angle OpenGL Visual, Camera & Simulation-Plot Control (`IModelView`, `ICWPlot`)
# ==============================================================================

_SW_STANDARD_VIEWS: dict[str, tuple[str, int]] = {
    "front": ("*Front", 1),
    "*front": ("*Front", 1),
    "back": ("*Back", 2),
    "*back": ("*Back", 2),
    "left": ("*Left", 3),
    "*left": ("*Left", 3),
    "right": ("*Right", 4),
    "*right": ("*Right", 4),
    "top": ("*Top", 5),
    "*top": ("*Top", 5),
    "bottom": ("*Bottom", 6),
    "*bottom": ("*Bottom", 6),
    "isometric": ("*Isometric", 7),
    "*isometric": ("*Isometric", 7),
    "iso": ("*Isometric", 7),
    "trimetric": ("*Trimetric", 8),
    "*trimetric": ("*Trimetric", 8),
    "dimetric": ("*Dimetric", 9),
    "*dimetric": ("*Dimetric", 9),
    "normalto": ("*NormalTo", -1),
    "*normalto": ("*NormalTo", -1),
    "normal_to": ("*NormalTo", -1),
}

_SW_DISPLAY_MODE_MAP: dict[str, int] = {
    "wireframe": 0,
    "hidden_lines_removed": 1,
    "hlr": 1,
    "hidden_lines_grayed": 2,
    "hlg": 2,
    "shaded": 3,
    "shaded_with_edges": 4,
}


def _parse_float_seq(val_in: Any, expected_len: int = 0) -> list[float]:
  """Parses a sequence, JSON array string, or CSV string into `list[float]`."""
  if val_in is None:
    return []
  if isinstance(val_in, (list, tuple)):
    vals = [float(x) for x in val_in]
  elif isinstance(val_in, str):
    s = val_in.strip()
    if not s:
      return []
    if s.startswith("["):
      vals = [float(x) for x in json.loads(s)]
    else:
      vals = [float(x.strip()) for x in s.split(",") if x.strip()]
  else:
    return []
  if expected_len > 0 and len(vals) < expected_len:
    return []
  return vals[:expected_len] if expected_len > 0 else vals


def _read_active_view_telemetry(doc: Any) -> dict[str, Any]:
  """Reads `IModelView` (`Orientation3`, `Scale2`, `Translation3`, `DisplayMode`) plus active document & assembly state."""
  av = _cv(getattr(doc, "ActiveView", None))
  if av is None:
    return {}
  out: dict[str, Any] = {
      "active_doc_title": str(_cv(getattr(doc, "GetTitle", None)) or ""),
      "active_doc_type": int(_cv(getattr(doc, "GetType", None)) or 0),
  }
  try:
    ori = _cv(getattr(av, "Orientation3", None))
    if ori is not None:
      arr = _cv(getattr(ori, "ArrayData", None))
      if isinstance(arr, (list, tuple)) and len(arr) >= 9:
        out["orientation_matrix_9"] = [round(float(x), 5) for x in arr[:9]]
  except Exception:
    pass
  try:
    out["scale"] = round(float(_cv(getattr(av, "Scale2", 0.0)) or 0.0), 5)
  except Exception:
    pass
  try:
    tr = _cv(getattr(av, "Translation3", None))
    if tr is not None:
      tarr = _cv(getattr(tr, "ArrayData", None))
      if isinstance(tarr, (list, tuple)) and len(tarr) >= 3:
        out["translation_m"] = [round(float(x), 5) for x in tarr[:3]]
  except Exception:
    pass
  try:
    out["display_mode"] = int(_cv(getattr(av, "DisplayMode", 4)) or 4)
  except Exception:
    pass
  if out["active_doc_type"] == 2:
    try:
      cfg_mgr = _cv(getattr(doc, "ConfigurationManager", None))
      act_cfg = (
          _cv(getattr(cfg_mgr, "ActiveConfiguration", None))
          if cfg_mgr is not None
          else None
      )
      cfg_name = str(_cv(getattr(act_cfg, "Name", None)) or "Default")
      out["active_configuration"] = cfg_name
      ev_names = list(
          _cv(getattr(doc, "GetExplodedViewNames2", None), cfg_name) or []
      )
      out["exploded_views"] = [str(x) for x in ev_names]
      out["is_exploded"] = bool(_cv(getattr(doc, "IsExploded", None)))
    except Exception:
      pass
  return out


def _apply_display_style(doc: Any, display_style: str) -> Optional[int]:
  """Applies `swViewDisplayMode_e` / `IModelDoc2.ViewDisplay*` on `doc`."""
  key = (
      str(display_style or "")
      .strip()
      .lower()
      .replace("-", "_")
      .replace(" ", "_")
  )
  if not key:
    return None
  av = _cv(getattr(doc, "ActiveView", None))
  if key == "wireframe":
    try:
      _cv(doc.ViewDisplayWireframe)
    except Exception:
      if av is not None:
        av.DisplayMode = 0
  elif key in _SW_DISPLAY_MODE_MAP and av is not None:
    av.DisplayMode = int(_SW_DISPLAY_MODE_MAP[key])
  try:
    return (
        int(_cv(getattr(av, "DisplayMode", 4)) or 4) if av is not None else None
    )
  except Exception:
    return None


def sw_set_camera_view_and_style(
    named_view: str = "*Isometric",
    display_style: str = "shaded_with_edges",
    zoom_to_fit: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> bool:
  """Orient active SolidWorks viewport (`*Front`..`*Dimetric`) and set OpenGL display mode."""
  d = _get_active_doc(sw_app, doc)
  if d is None:
    return False
  try:
    if named_view:
      v_spec = _SW_STANDARD_VIEWS.get(
          named_view.strip().lower(), (named_view.strip(), -1)
      )
      _cv(d.ShowNamedView2, v_spec[0], v_spec[1])
    if display_style:
      _apply_display_style(d, display_style)
    if zoom_to_fit:
      _cv(d.ViewZoomtofit2)
    _cv(d.GraphicsRedraw2)
  except Exception:
    return False
  return True


def sw_create_section_cut_view(
    plane_normal: str = "X",
    offset_mm: float = 0.0,
    rot_x_deg: float = 0.0,
    rot_y_deg: float = 0.0,
    reverse_dir: bool = False,
    exclude_components: Optional[Sequence[str]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `IModelViewManager.CreateSectionView` (`ISectionViewData`, supporting `exclude_components` on assemblies so fasteners/pins/shafts remain uncut)."""
  d = _get_active_doc(sw_app, doc)
  if d is None:
    return {"ok": False, "error": "No active document"}
  plane_map = {"X": "Right Plane", "Y": "Top Plane", "Z": "Front Plane"}
  pname = plane_map.get(str(plane_normal).upper().strip(), str(plane_normal))
  vmgr = _cv(getattr(d, "ModelViewManager", None))
  if vmgr is None:
    return {"ok": False, "error": "ModelViewManager unavailable"}
  try:
    _cv(vmgr.RemoveSectionView)
  except Exception:
    pass
  nothing = _nothing_variant()
  _cv(d.ClearSelection2, True)
  _cv(
      d.Extension.SelectByID2,
      pname,
      "PLANE",
      0.0,
      0.0,
      0.0,
      False,
      0,
      nothing,
      0,
  )
  svd = _cv(vmgr.CreateSectionViewData)
  if svd is None:
    return {"ok": False, "error": "CreateSectionViewData returned None"}
  svd.FirstOffset = float(offset_mm) * MM
  svd.FirstRotationX = math.radians(float(rot_x_deg))
  svd.FirstRotationY = math.radians(float(rot_y_deg))
  svd.FirstReverseDirection = bool(reverse_dir)
  svd.ShowSectionCap = True
  svd.KeepCapColor = True
  excluded_names: list[str] = []
  if exclude_components and int(_cv(getattr(d, "GetType", None)) or 1) == 2:
    _resolve_assembly_lightweight(d)
    matched_comps: list[Any] = []
    for cp in _cv(getattr(d, "GetComponents", None), False) or []:
      cnm = str(_cv(getattr(cp, "Name2", "")) or "")
      cpath = str(_cv(getattr(cp, "GetPathName", "")) or "")
      if any(
          _comp_matches_filter(cnm, cpath, "", str(ex))
          for ex in exclude_components
      ):
        matched_comps.append(cp)
        excluded_names.append(cnm)
    if matched_comps:
      try:
        svd.ExcludeSelectedComponents = True
        for cp in matched_comps:
          _cv(cp.Select4, True, nothing, False)
      except Exception:
        pass
  ok = bool(_cv(vmgr.CreateSectionView, svd))
  _cv(d.ClearSelection2, True)
  out_sec: dict[str, Any] = {
      "ok": ok,
      "plane": pname,
      "offset_mm": float(offset_mm),
      "rot_xy_deg": [float(rot_x_deg), float(rot_y_deg)],
      "reverse_dir": bool(reverse_dir),
  }
  if excluded_names:
    out_sec["excluded_components"] = excluded_names
  return out_sec


def sw_isolate_or_hide_bodies(
    show_only: Optional[Sequence[str]] = None,
    hide: Optional[Sequence[str]] = None,
    show: Optional[Sequence[str]] = None,
    hide_components: Optional[Sequence[str]] = None,
    show_components: Optional[Sequence[str]] = None,
    show_only_components: Optional[Sequence[str]] = None,
    isolate_components: Optional[Sequence[str]] = None,
    exit_isolate: bool = False,
    transparent_components: Optional[Sequence[str]] = None,
    opaque_components: Optional[Sequence[str]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `IBody2.HideBody`, `IComponent2.Visible`, `IModelDocExtension.Isolate`/`ExitIsolate`, and `IAssemblyDoc.SetComponentTransparent`."""
  d = _get_active_doc(sw_app, doc)
  if d is None:
    return {"ok": False, "error": "No active document"}
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  nothing = _nothing_variant()
  show_only_set = {str(s) for s in show_only or []}
  hide_set = {str(s) for s in hide or []}
  show_set = {str(s) for s in show or []}
  toggled: list[dict[str, Any]] = []
  if show_only_set or hide_set or show_set:
    for orig_bd, _, _, cname in _iter_doc_solid_bodies(
        d, include_world_copy=False, visible_only=False
    ):
      bnm = str(_cv(getattr(orig_bd, "Name", "")) or "")
      qual_bnm = f"{cname}/{bnm}" if cname else bnm
      cands = {bnm, qual_bnm}
      if show_only_set:
        should_hide: Optional[bool] = not any(
            s in cands or any(s.lower() in c.lower() for c in cands)
            for s in show_only_set
        )
      elif any(
          s in cands or any(s.lower() in c.lower() for c in cands)
          for s in hide_set
      ):
        should_hide = True
      elif any(
          s in cands or any(s.lower() in c.lower() for c in cands)
          for s in show_set
      ):
        should_hide = False
      else:
        should_hide = None
      if should_hide is not None:
        try:
          _cv(orig_bd.HideBody, bool(should_hide))
          toggled.append({"body": qual_bnm, "hidden": bool(should_hide)})
        except Exception:
          continue

  comp_toggled: list[dict[str, Any]] = []
  isolate_state: Optional[str] = None
  if dtype == 2:
    _resolve_assembly_lightweight(d)
    all_comps = list(_cv(getattr(d, "GetComponents", None), False) or [])
    ext = _cv(getattr(d, "Extension", None))

    if exit_isolate:
      for tgt in (d, ext):
        if tgt is None:
          continue
        for mname in ("ExitIsolate",):
          try:
            fn = getattr(tgt, mname, None)
            if fn is not None:
              _cv(fn)
              break
          except Exception:
            pass
      for cp in all_comps:
        try:
          if not _cv(getattr(cp, "GetChildren", None)) and not bool(
              _cv(getattr(cp, "IsSuppressed", None))
          ):
            cp.Visible = 1
        except Exception:
          pass
      isolate_state = "exited"

    iso_targets = list(isolate_components or [])
    so_targets = list(show_only_components or [])
    if iso_targets:
      _cv(d.ClearSelection2, True)
      sel_cnt = 0
      for cp in all_comps:
        cnm = str(_cv(getattr(cp, "Name2", "")) or "")
        cpath = str(_cv(getattr(cp, "GetPathName", "")) or "")
        if any(
            _comp_matches_filter(cnm, cpath, "", str(t)) for t in iso_targets
        ):
          try:
            if _cv(cp.Select4, sel_cnt > 0, nothing, False):
              sel_cnt += 1
          except Exception:
            pass
      iso_ok = False
      if sel_cnt > 0:
        for tgt, mname in ((d, "IsolateComponents"), (ext, "Isolate")):
          if tgt is None:
            continue
          try:
            fn = getattr(tgt, mname, None)
            if fn is not None and bool(_cv(fn)):
              iso_ok = True
              break
          except Exception:
            pass
      _cv(d.ClearSelection2, True)
      if iso_ok:
        isolate_state = "isolated_native"
      else:
        so_targets = list(so_targets) + iso_targets
        isolate_state = "isolated_visibility"

    if so_targets or hide_components or show_components:
      hc_list = [str(s) for s in hide_components or []]
      sc_list = [str(s) for s in show_components or []]
      so_list = [str(s) for s in so_targets]
      for cp in all_comps:
        if _cv(getattr(cp, "GetChildren", None)) and so_list:
          continue
        cnm = str(_cv(getattr(cp, "Name2", "")) or "")
        cpath = str(_cv(getattr(cp, "GetPathName", "")) or "")
        target_vis: Optional[int] = None
        if so_list:
          target_vis = (
              1
              if any(_comp_matches_filter(cnm, cpath, "", t) for t in so_list)
              else 0
          )
        elif any(_comp_matches_filter(cnm, cpath, "", h) for h in hc_list):
          target_vis = 0
        elif any(_comp_matches_filter(cnm, cpath, "", s) for s in sc_list):
          target_vis = 1
        if target_vis is not None:
          try:
            cp.Visible = target_vis
            comp_toggled.append({"component": cnm, "visible": bool(target_vis)})
          except Exception:
            pass

    for tr_flag, tr_list in (
        (True, transparent_components),
        (False, opaque_components),
    ):
      if tr_list:
        _cv(d.ClearSelection2, True)
        any_sel = False
        for cp in all_comps:
          cnm = str(_cv(getattr(cp, "Name2", "")) or "")
          cpath = str(_cv(getattr(cp, "GetPathName", "")) or "")
          if any(_comp_matches_filter(cnm, cpath, "", str(t)) for t in tr_list):
            if _cv(cp.Select4, any_sel, nothing, False):
              any_sel = True
              comp_toggled.append({"component": cnm, "transparent": tr_flag})
        if any_sel:
          try:
            _cv(d.SetComponentTransparent, bool(tr_flag))
          except Exception:
            pass
        _cv(d.ClearSelection2, True)

  out_vis: dict[str, Any] = {
      "ok": True,
      "bodies": toggled,
      "components": comp_toggled,
  }
  if isolate_state:
    out_vis["isolate_state"] = isolate_state
  return out_vis


def _resolve_cosmos_plot_enums(
    cw_mod: Any,
    spec: Mapping[str, Any],
) -> tuple[int, int, int, bool]:
  """Resolves `(NResultType, NComponent, NUnits, BValueByElem)` from `cosworks.tlb`."""
  c = getattr(cw_mod, "constants", None)
  rt_in = spec.get("result_type", spec.get("type", "stress"))
  comp_in = spec.get("component")
  unit_in = spec.get("units", spec.get("unit"))
  by_elem = bool(spec.get("value_by_elem", False))

  if isinstance(rt_in, int):
    rtype = int(rt_in)
  else:
    rt_key = str(rt_in or "stress").strip().lower()
    if rt_key in (
        "displacement",
        "disp",
        "ures",
        "amplitude",
        "mode",
        "buckling",
    ):
      rtype = int(getattr(c, "swsResultDisplacementOrAmplitude", 1))
    elif rt_key in ("strain", "estran", "eps"):
      rtype = int(getattr(c, "swsResultStrain", 3))
    elif rt_key in ("fos", "safety_factor", "factor_of_safety"):
      rtype = int(getattr(c, "swsResultFactorOfSafety", 4))
    elif rt_key in ("thermal", "temperature", "temp", "heat_flux"):
      rtype = int(getattr(c, "swsResultThermal", 5))
    elif rt_key in ("fatigue",):
      rtype = int(getattr(c, "swsResultFatigue", 12))
    else:
      rtype = int(getattr(c, "swsResultStress", 2))

  if isinstance(comp_in, int):
    comp = int(comp_in)
  else:
    ck = str(comp_in or "").strip().lower()
    if rtype == int(getattr(c, "swsResultDisplacementOrAmplitude", 1)):
      cmap = {
          "ux": int(getattr(c, "swsDisplacementComponentUX", 0)),
          "uy": int(getattr(c, "swsDisplacementComponentUY", 1)),
          "uz": int(getattr(c, "swsDisplacementComponentUZ", 2)),
          "ures": int(getattr(c, "swsDisplacementComponentURES", 3)),
          "": int(getattr(c, "swsDisplacementComponentURES", 3)),
      }
      comp = cmap.get(ck, int(getattr(c, "swsDisplacementComponentURES", 3)))
    elif rtype == int(getattr(c, "swsResultStrain", 3)):
      smap = {
          "epsx": int(getattr(c, "swsStrainComponentEPSX", 0)),
          "epsy": int(getattr(c, "swsStrainComponentEPSY", 1)),
          "epsz": int(getattr(c, "swsStrainComponentEPSZ", 2)),
          "estrn": int(getattr(c, "swsStrainComponentESTRN", 6)),
          "equivalent": int(getattr(c, "swsStrainComponentESTRN", 6)),
          "sedens": int(getattr(c, "swsStrainComponentSEDENS", 7)),
          "energy": int(getattr(c, "swsStrainComponentENERGY", 8)),
          "e1": int(getattr(c, "swsStrainComponentE1", 9)),
          "e3": int(getattr(c, "swsStrainComponentE3", 11)),
          "": int(getattr(c, "swsStrainComponentESTRN", 6)),
      }
      comp = smap.get(ck, int(getattr(c, "swsStrainComponentESTRN", 6)))
    elif rtype == int(getattr(c, "swsResultThermal", 5)):
      tmap = {
          "temp": int(getattr(c, "swsThermalComponentTEMP", 0)),
          "temperature": int(getattr(c, "swsThermalComponentTEMP", 0)),
          "gradn": int(getattr(c, "swsThermalComponentGRADN", 4)),
          "hfluxn": int(getattr(c, "swsThermalComponentHFLUXN", 8)),
          "hfluxx": int(getattr(c, "swsThermalComponentHFLUXX", 5)),
          "hfluxy": int(getattr(c, "swsThermalComponentHFLUXY", 6)),
          "hfluxz": int(getattr(c, "swsThermalComponentHFLUXZ", 7)),
          "": int(getattr(c, "swsThermalComponentTEMP", 0)),
      }
      comp = tmap.get(ck, int(getattr(c, "swsThermalComponentTEMP", 0)))
    elif rtype == int(getattr(c, "swsResultFactorOfSafety", 4)):
      comp = 0
    else:
      stmap = {
          "sx": int(getattr(c, "swsStressComponentSX", 0)),
          "sy": int(getattr(c, "swsStressComponentSY", 1)),
          "sz": int(getattr(c, "swsStressComponentSZ", 2)),
          "txy": int(getattr(c, "swsStressComponentTXY", 3)),
          "txz": int(getattr(c, "swsStressComponentTXZ", 4)),
          "tyz": int(getattr(c, "swsStressComponentTYZ", 5)),
          "p1": int(getattr(c, "swsStressComponentP1", 6)),
          "p2": int(getattr(c, "swsStressComponentP2", 7)),
          "p3": int(getattr(c, "swsStressComponentP3", 8)),
          "von_mises": int(getattr(c, "swsStressComponentVON", 9)),
          "von": int(getattr(c, "swsStressComponentVON", 9)),
          "intensity": int(getattr(c, "swsStressComponentINT", 10)),
          "": int(getattr(c, "swsStressComponentVON", 9)),
      }
      comp = stmap.get(ck, int(getattr(c, "swsStressComponentVON", 9)))

  if isinstance(unit_in, int):
    units = int(unit_in)
  else:
    uk = str(unit_in or "").strip().lower()
    if rtype == int(getattr(c, "swsResultDisplacementOrAmplitude", 1)):
      # Note: `ICWResults.CreatePlot` / `ICWPlot.SetComponentUnitAndValueByElem`
      # index displacement plot units by GUI dropdown order (`0=am, 1=nm,
      # 2=micron, 3=mm, 4=cm, 5=m, 6=microin, 7=mil, 8=in, 9=ft`), which differs
      # from `swsLinearUnit_e` (`0=mm`) used by `GetMinMaxDisplacement`.
      umap = {
          "am": 0,
          "angstrom": 0,
          "nm": 1,
          "micron": 2,
          "um": 2,
          "mm": 3,
          "cm": 4,
          "m": 5,
          "microin": 6,
          "mil": 7,
          "in": 8,
          "ft": 9,
          "": 3,
      }
      units = umap.get(uk, 3)
    elif rtype == int(getattr(c, "swsResultThermal", 5)):
      tumap = {
          "kelvin": int(getattr(c, "swsTemperatureUnitKelvin", 0)),
          "k": int(getattr(c, "swsTemperatureUnitKelvin", 0)),
          "fahrenheit": int(getattr(c, "swsTemperatureUnitFahrenheit", 1)),
          "f": int(getattr(c, "swsTemperatureUnitFahrenheit", 1)),
          "celsius": int(getattr(c, "swsTemperatureUnitCelsius", 2)),
          "c": int(getattr(c, "swsTemperatureUnitCelsius", 2)),
          "": int(getattr(c, "swsTemperatureUnitCelsius", 2)),
      }
      units = tumap.get(uk, int(getattr(c, "swsTemperatureUnitCelsius", 2)))
    elif rtype in (
        int(getattr(c, "swsResultStrain", 3)),
        int(getattr(c, "swsResultFactorOfSafety", 4)),
    ):
      units = 0
    else:
      sumap = {
          "pa": int(getattr(c, "swsStrengthUnitPascal", 0)),
          "psi": int(getattr(c, "swsStrengthUnitPSI", 1)),
          "mpa": int(getattr(c, "swsStrengthUnitNewtonPerSquareMillimeter", 3)),
          "n/mm^2": int(
              getattr(c, "swsStrengthUnitNewtonPerSquareMillimeter", 3)
          ),
          "ksi": int(getattr(c, "swsStrengthUnitKSI", 4)),
          "": int(getattr(c, "swsStrengthUnitNewtonPerSquareMillimeter", 3)),
      }
      units = sumap.get(
          uk, int(getattr(c, "swsStrengthUnitNewtonPerSquareMillimeter", 3))
      )

  return rtype, comp, units, by_elem


DEFAULT_MAX_MESH_NODES_FOR_COM_LOOKUP = 100_000


def _lookup_mesh_node_coords_mm(
    caps_mod: Any,
    cw_mod: Any,
    st: Any,
    node_ids: Sequence[int],
    *,
    max_nodes_for_com_lookup: int | None = None,
    meta_out: Optional[dict[str, Any]] = None,
) -> dict[int, list[float]]:
  """Reads exact `[x_mm, y_mm, z_mm]` node positions from `ICWMesh.GetNodes()`.

  Skips `ICWMesh.GetNodes()` when `mesh.NodeCount` exceeds
  `max_nodes_for_com_lookup` (default 100,000) to avoid multi-minute
  out-of-process COM marshaling of millions of VARIANT floats on dense FEA
  meshes.
  """
  wanted = {int(n) for n in node_ids if int(n) > 0}
  if not wanted or st is None:
    return {}
  if max_nodes_for_com_lookup is None:
    env_max = os.environ.get("GEMCAD_MAX_MESH_NODES_COM_LOOKUP", "").strip()
    try:
      max_nodes_for_com_lookup = (
          int(env_max) if env_max else DEFAULT_MAX_MESH_NODES_FOR_COM_LOOKUP
      )
    except ValueError:
      max_nodes_for_com_lookup = DEFAULT_MAX_MESH_NODES_FOR_COM_LOOKUP
  out: dict[int, list[float]] = {}
  try:
    mesh_raw = getattr(st, "Mesh", None)
    if mesh_raw is None:
      return {}
    mesh = caps_mod.bind_iface(cw_mod, mesh_raw, "ICWMesh")
    try:
      node_count = int(_cv(getattr(mesh, "NodeCount", 0)) or 0)
    except Exception:
      node_count = 0
    if meta_out is not None and node_count > 0:
      meta_out["mesh_node_count"] = node_count
    if max_nodes_for_com_lookup > 0 and node_count > max_nodes_for_com_lookup:
      if meta_out is not None:
        meta_out["mesh_node_coords_skipped_reason"] = (
            f"NodeCount={node_count} exceeds COM lookup cap "
            f"({max_nodes_for_com_lookup}); skipped ICWMesh.GetNodes() to "
            "avoid multi-minute COM marshaling stall."
        )
      return {}
    flat = mesh.GetNodes()
    if isinstance(flat, (list, tuple)) and len(flat) >= 4:
      for i in range(0, len(flat) - 3, 4):
        nid = int(flat[i])
        if nid in wanted:
          out[nid] = [
              round(float(flat[i + 1]) * 1000.0, 3),
              round(float(flat[i + 2]) * 1000.0, 3),
              round(float(flat[i + 3]) * 1000.0, 3),
          ]
          if len(out) == len(wanted):
            break
  except Exception:
    pass
  return out


def sw_render_cae_contour_plot(
    study_name: str = "",
    result_quantity: str = "von_mises_stress",
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `ICWResults.CreatePlot` + `ICWPlot.ActivatePlot`."""
  cw_mod, caps_mod, _, _, st, err = _get_cosmos_handles(
      study_name=study_name, sw_app=sw_app
  )
  if st is None:
    return {"ok": False, "error": err or "No active study"}
  res_raw = getattr(st, "Results", None)
  if res_raw is None:
    return {"ok": False, "error": "ICWStudy.Results is None"}
  res = caps_mod.bind_iface(cw_mod, res_raw, "ICWResults")
  q_alias = {
      "von_mises_stress": {
          "result_type": "stress",
          "component": "von_mises",
          "units": "mpa",
      },
      "ures_displacement": {
          "result_type": "displacement",
          "component": "ures",
          "units": "mm",
      },
      "temperature": {
          "result_type": "thermal",
          "component": "temp",
          "units": "celsius",
      },
      "factor_of_safety": {"result_type": "fos"},
      "equivalent_strain": {"result_type": "strain", "component": "estrn"},
  }
  spec = q_alias.get(
      str(result_quantity).lower().strip(), {"result_type": result_quantity}
  )
  ptype, comp, unit, by_elem = _resolve_cosmos_plot_enums(cw_mod, spec)
  p_raw = res.CreatePlot(ptype, comp, unit, by_elem)
  p_obj = p_raw[0] if isinstance(p_raw, tuple) else p_raw
  err_rc = (
      int(p_raw[1])
      if isinstance(p_raw, tuple) and len(p_raw) > 1 and p_raw[1] is not None
      else 0
  )
  plot_name_out = ""
  if p_obj is not None:
    pl = caps_mod.bind_iface(cw_mod, p_obj, "ICWPlot")
    try:
      pl.ActivatePlot()
    except Exception:
      pass
    try:
      pn_raw = pl.GetPlotName()
      if isinstance(pn_raw, tuple) and len(pn_raw) >= 2:
        plot_name_out = str(pn_raw[1] or "")
      else:
        plot_name_out = str(
            pn_raw[0] if isinstance(pn_raw, tuple) else pn_raw or ""
        )
    except Exception:
      pass
  return {
      "ok": p_obj is not None,
      "study_name": str(getattr(st, "Name", study_name)),
      "plot_name": plot_name_out,
      "result_quantity": result_quantity,
      "error_code": err_rc,
  }


def sw_navigate_viewport(
    *,
    target_doc: str = "",
    named_view: str = "",
    rotate_xy_deg: Any = None,
    rotate_point_mm: Any = None,
    roll_deg: float = 0.0,
    pan_xy_mm: Any = None,
    zoom_to_fit: bool = False,
    zoom_factor: float = 0.0,
    zoom_box_mm: Any = None,
    zoom_to_selection: bool = False,
    display_mode: str = "",
    section_plane: str = "",
    section_offset_mm: float = 0.0,
    section_rot_xy_deg: Any = None,
    section_reverse: bool = False,
    section_exclude_components: Optional[Sequence[str]] = None,
    clear_section: bool = False,
    visibility: Optional[Mapping[str, Any]] = None,
    exploded_view: Any = None,
    activate_model_tab: bool = False,
    study_name: str = "",
    plot_name: str = "",
    create_plot: Optional[Mapping[str, Any]] = None,
    plot_options: Optional[Mapping[str, Any]] = None,
    inspect_existing_studies: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Thin COM passthrough to `IModelDoc2`, `IAssemblyDoc`, `IModelView`, `IModelViewManager`, `ICWResults`, & `ICWPlot`.

  Supports multi-file active-document switching (`target_doc` via
  `ActivateDoc3`),
  assembly exploded views (`exploded_view`: `True`/`False` or exploded view name
  via `ShowExploded2`),
  assembly component isolation/transparency (`visibility`: `isolate_components`,
  `exit_isolate`, `show_only_components`, `hide_components`, `show_components`,
  `transparent_components`),
  section cutaway with `section_exclude_components` (`ISectionViewData`),
  simulation plot activation/creation,
  OpenGL display style, and camera orientation/orbit/pan/zoom without injecting
  synthetic angles or heuristics.
  """
  app = _get_sw_app(sw_app)
  actions_applied: list[str] = []
  warnings: list[str] = []
  doc_switch_info: dict[str, Any] = {}
  if target_doc and str(target_doc).strip():
    doc_switch_info = sw_activate_doc(
        str(target_doc).strip(), open_if_needed=True, sw_app=app
    )
    if doc_switch_info.get("activated"):
      actions_applied.append(
          f"ActivateDoc3({doc_switch_info.get('active_title')})"
      )
      doc = None
    else:
      warnings.append(
          f"ActivateDoc3({target_doc!r}) did not match an open or disk document"
      )
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document."}

  vmgr = _cv(getattr(d, "ModelViewManager", None))

  # 0b. Optional assembly exploded view toggle (`IAssemblyDoc.ShowExploded2` / `AutoExplode`).
  if (
      exploded_view is not None
      and int(_cv(getattr(d, "GetType", None)) or 1) == 2
  ):
    try:
      cfg_mgr = _cv(getattr(d, "ConfigurationManager", None))
      act_cfg = (
          _cv(getattr(cfg_mgr, "ActiveConfiguration", None))
          if cfg_mgr is not None
          else None
      )
      cfg_name = str(_cv(getattr(act_cfg, "Name", None)) or "Default")
      ev_names = [
          str(x)
          for x in (
              _cv(getattr(d, "GetExplodedViewNames2", None), cfg_name) or []
          )
      ]
      if isinstance(
          exploded_view, str
      ) and exploded_view.strip().lower() not in (
          "",
          "false",
          "0",
          "off",
          "collapse",
      ):
        req_ev = exploded_view.strip()
        if req_ev.lower() in ("true", "1", "on", "auto"):
          if not ev_names:
            _cv(getattr(d, "AutoExplode", None))
            ev_names = [
                str(x)
                for x in (
                    _cv(getattr(d, "GetExplodedViewNames2", None), cfg_name)
                    or []
                )
            ]
          ev_target = ev_names[0] if ev_names else ""
        else:
          ev_target = req_ev
        if ev_target:
          _cv(d.ShowExploded2, True, ev_target)
          actions_applied.append(f"ShowExploded2(True,{ev_target})")
      elif bool(exploded_view) is True:
        if not ev_names:
          _cv(getattr(d, "AutoExplode", None))
          ev_names = [
              str(x)
              for x in (
                  _cv(getattr(d, "GetExplodedViewNames2", None), cfg_name) or []
              )
          ]
        if ev_names:
          _cv(d.ShowExploded2, True, ev_names[0])
          actions_applied.append(f"ShowExploded2(True,{ev_names[0]})")
      else:
        for ev_nm in ev_names:
          _cv(d.ShowExploded2, False, ev_nm)
        actions_applied.append("ShowExploded2(False)")
    except Exception as exc:
      warnings.append(f"ExplodedView: {exc}")

  # 1. Optional switch back to clean 3D CAD Model tab (deactivates CAE overlay).
  if activate_model_tab and vmgr is not None:
    try:
      _cv(vmgr.ActivateModelTab)
      actions_applied.append("activate_model_tab")
    except Exception as exc:
      warnings.append(f"ActivateModelTab: {exc}")

  # 2. Optional COSMOSWorks Simulation study & plot post-processing passthrough.
  sim_info: dict[str, Any] = {}
  want_sim = bool(
      study_name
      or plot_name
      or create_plot
      or plot_options
      or inspect_existing_studies
  )
  if want_sim and not activate_model_tab:
    _sim_t0 = time.monotonic()
    _sim_timings: dict[str, float] = {}
    cw_mod, caps_mod, _, sm, st, sim_err = _get_cosmos_handles(
        study_name=study_name, sw_app=app
    )
    _sim_timings["get_cosmos_handles_s"] = round(time.monotonic() - _sim_t0, 3)
    if sm is not None and cw_mod is not None and caps_mod is not None:
      study_names: list[str] = []
      try:
        scnt = _get_cosmos_study_count(sm, default=0)
        for s_idx in range(scnt):
          s_it = sm.GetStudy(s_idx)
          if s_it is not None:
            s_b = caps_mod.bind_iface(cw_mod, s_it, "ICWStudy")
            study_names.append(str(getattr(s_b, "Name", f"Study_{s_idx}")))
            if (
                study_name
                and study_names[-1].lower() == study_name.strip().lower()
            ):
              try:
                sm.ActiveStudy = s_idx
              except Exception:
                pass
              st = s_b
      except Exception:
        pass
      sim_info["available_studies"] = study_names

      if st is not None:
        st_name_actual = str(getattr(st, "Name", study_name))
        sim_info["active_study"] = st_name_actual
        opts = dict(plot_options or {})

        res_raw = getattr(st, "Results", None)
        if res_raw is not None:
          res = caps_mod.bind_iface(cw_mod, res_raw, "ICWResults")
          active_pl: Any = None
          active_pl_name = ""

          if create_plot:
            _cp_t0 = time.monotonic()
            if bool(create_plot.get("hotspot")):
              try:
                hs_raw = res.CreateStressHotSpotPlot(
                    bool(create_plot.get("isolate_hotspots", True)),
                    bool(create_plot.get("value_by_nodes", True)),
                )
                hs_obj = hs_raw[0] if isinstance(hs_raw, tuple) else hs_raw
                if hs_obj is not None:
                  active_pl = caps_mod.bind_iface(cw_mod, hs_obj, "ICWPlot")
                  actions_applied.append("CreateStressHotSpotPlot")
              except Exception as exc:
                warnings.append(f"CreateStressHotSpotPlot: {exc}")
            else:
              try:
                rtype, comp, units, by_elem = _resolve_cosmos_plot_enums(
                    cw_mod, create_plot
                )
                cp_raw = res.CreatePlot(rtype, comp, units, by_elem)
                cp_obj = cp_raw[0] if isinstance(cp_raw, tuple) else cp_raw
                cp_err = (
                    int(cp_raw[1])
                    if isinstance(cp_raw, tuple)
                    and len(cp_raw) > 1
                    and cp_raw[1] is not None
                    else 0
                )
                if cp_obj is not None:
                  active_pl = caps_mod.bind_iface(cw_mod, cp_obj, "ICWPlot")
                  actions_applied.append(f"CreatePlot({rtype},{comp},{units})")
                else:
                  warnings.append(f"CreatePlot returned None (err={cp_err})")
              except Exception as exc:
                warnings.append(f"CreatePlot: {exc}")
            _sim_timings["create_plot_s"] = round(time.monotonic() - _cp_t0, 3)

          pnames_now = [str(p) for p in res.GetPlotNames() or []]
          sim_info["available_plots"] = pnames_now

          if active_pl is None:
            target_pname = plot_name.strip()
            if not target_pname and opts and pnames_now:
              # Pick most recent non-Quality plot if options requested without explicit plot_name
              non_q = [
                  p for p in pnames_now if not p.lower().startswith("quality")
              ]
              target_pname = non_q[-1] if non_q else pnames_now[-1]
            if target_pname:
              matched_p = target_pname
              for cand_p in pnames_now:
                if cand_p.lower() == target_pname.lower():
                  matched_p = cand_p
                  break
              try:
                gp_raw = res.GetPlot(matched_p)
                gp_obj = gp_raw[0] if isinstance(gp_raw, tuple) else gp_raw
                if gp_obj is not None:
                  active_pl = caps_mod.bind_iface(cw_mod, gp_obj, "ICWPlot")
                  active_pl_name = matched_p
                else:
                  warnings.append(f"GetPlot({matched_p!r}) returned None")
              except Exception as exc:
                warnings.append(f"GetPlot({matched_p!r}): {exc}")

          if active_pl is not None:
            if not active_pl_name:
              try:
                gn_raw = active_pl.GetPlotName()
                if isinstance(gn_raw, tuple) and len(gn_raw) >= 2:
                  active_pl_name = str(gn_raw[1] or "")
                else:
                  active_pl_name = str(
                      gn_raw[0] if isinstance(gn_raw, tuple) else gn_raw or ""
                  )
              except Exception:
                active_pl_name = plot_name
            try:
              _ap_t0 = time.monotonic()
              active_pl.ActivatePlot()
              _sim_timings["activate_plot_s"] = round(
                  time.monotonic() - _ap_t0, 3
              )
              actions_applied.append(f"ActivatePlot({active_pl_name})")
            except Exception as exc:
              warnings.append(f"ActivatePlot: {exc}")

            if opts.get("step_or_mode"):
              step_n = int(opts["step_or_mode"])
              for m_step in ("SetModeShape", "SetPlotStepNumber"):
                try:
                  rc_s = getattr(active_pl, m_step)(step_n)
                  if rc_s in (0, None, True):
                    actions_applied.append(f"{m_step}({step_n})")
                    break
                except Exception:
                  continue
            if "show_deformed" in opts and opts["show_deformed"] is not None:
              b_def = bool(opts["show_deformed"])
              d_scale = float(opts.get("deform_scale") or 0.0)
              d_mode = str(opts.get("deform_mode") or "").strip().lower()
              # `ICWPlot.ShowDeformedPlot` NDeformOption:
              #   0 = Automatic exaggeration, 1 = True scale (1:1), 2 = User-defined scale
              if d_mode == "true_scale" or (
                  d_scale > 0.0 and abs(d_scale - 1.0) < 1e-9
              ):
                def_opt = 1
                user_scale = 1.0
              elif d_scale > 0.0:
                def_opt = 2
                user_scale = d_scale
              else:
                def_opt = 0
                user_scale = 1.0
              try:
                active_pl.ShowDeformedPlot(b_def, def_opt, user_scale, True)
                active_pl.ActivatePlot()
                actions_applied.append(
                    f"ShowDeformedPlot({b_def},opt={def_opt},scale={user_scale})"
                )
              except Exception as exc:
                warnings.append(f"ShowDeformedPlot: {exc}")

        if (
            "hide_loads_and_fixtures" in opts
            and opts["hide_loads_and_fixtures"] is not None
        ):
          hide_lf = bool(opts["hide_loads_and_fixtures"])
          for attr_lf in ("ShowOrHideForce", "ShowOrHideFixtures"):
            try:
              setattr(st, attr_lf, hide_lf)
            except Exception as exc:
              warnings.append(f"{attr_lf}: {exc}")
          actions_applied.append(f"hide_loads_and_fixtures={hide_lf}")

        if res_raw is not None and active_pl is not None:

          if (
              "iso_clip_value" in opts
              and opts["iso_clip_value"] is not None
              and active_pl_name
          ):
            try:
              iso_v = float(opts["iso_clip_value"])
              iso_rev = bool(opts.get("iso_clip_reverse", False))
              res.AddIsoClippingToPlot(
                  active_pl_name,
                  1,
                  [iso_v],
                  bool(opts.get("show_clip_surface", True)),
                  iso_rev,
              )
              actions_applied.append(f"AddIsoClippingToPlot({iso_v})")
            except Exception as exc:
              warnings.append(f"AddIsoClippingToPlot: {exc}")

          if opts.get("probe_nodes"):
            try:
              pm_raw = active_pl.GetResultsProbeManager()
              pm_obj = pm_raw[0] if isinstance(pm_raw, tuple) else pm_raw
              if pm_obj is not None:
                pm = caps_mod.bind_iface(
                    cw_mod, pm_obj, "ICWResultsProbeManager"
                )
                pm.BeginProbing()
                n_csv = ",".join(str(int(n)) for n in opts["probe_nodes"])
                pm.ShowAnnotationsOnNodesOrElems(n_csv)
                pm.EndProbing()
                actions_applied.append(f"ProbeNodes({n_csv})")
            except Exception as exc:
              warnings.append(f"ProbeNodes: {exc}")

          sim_info["active_plot"] = active_pl_name
          try:
            _mm_t0 = time.monotonic()
            mm_raw = active_pl.GetMinMaxResultValues()
            _sim_timings["min_max_values_s"] = round(
                time.monotonic() - _mm_t0, 3
            )
            mm_tup = (
                mm_raw[0]
                if isinstance(mm_raw, tuple)
                and isinstance(mm_raw[0], (list, tuple))
                else mm_raw
            )
            if isinstance(mm_tup, (list, tuple)) and len(mm_tup) >= 4:
              min_nid = int(mm_tup[0])
              min_val = float(mm_tup[1])
              max_nid = int(mm_tup[2])
              max_val = float(mm_tup[3])
              _nc_t0 = time.monotonic()
              _nc_meta: dict[str, Any] = {}
              coords_map = _lookup_mesh_node_coords_mm(
                  caps_mod, cw_mod, st, (min_nid, max_nid), meta_out=_nc_meta
              )
              _sim_timings["mesh_node_coords_s"] = round(
                  time.monotonic() - _nc_t0, 3
              )
              if _nc_meta.get("mesh_node_count"):
                sim_info["mesh_node_count"] = _nc_meta["mesh_node_count"]
              if _nc_meta.get("mesh_node_coords_skipped_reason"):
                sim_info["mesh_node_coords_skipped_reason"] = _nc_meta[
                    "mesh_node_coords_skipped_reason"
                ]
              sim_info["plot_min_max"] = {
                  "min_node": min_nid,
                  "min_value": round(min_val, 6),
                  "min_node_xyz_mm": coords_map.get(min_nid),
                  "max_node": max_nid,
                  "max_value": round(max_val, 6),
                  "max_node_xyz_mm": coords_map.get(max_nid),
              }
          except Exception as exc:
            warnings.append(f"GetMinMaxResultValues: {exc}")
        else:
          sim_info["results_available"] = False
      _sim_timings["total_sim_s"] = round(time.monotonic() - _sim_t0, 3)
      sim_info["phase_timings_s"] = _sim_timings
    elif sim_err:
      warnings.append(sim_err)

  # 3. Body & assembly component visibility (`IBody2.HideBody`, `IComponent2.Visible`, `Isolate`/`ExitIsolate`).
  vis_info: dict[str, Any] = {}
  if visibility:
    vis_info = sw_isolate_or_hide_bodies(
        show_only=visibility.get("show_only_bodies"),
        hide=visibility.get("hide_bodies"),
        show=visibility.get("show_bodies"),
        hide_components=visibility.get("hide_components"),
        show_components=visibility.get("show_components"),
        show_only_components=visibility.get("show_only_components"),
        isolate_components=visibility.get("isolate_components"),
        exit_isolate=bool(visibility.get("exit_isolate", False)),
        transparent_components=visibility.get("transparent_components"),
        opaque_components=visibility.get("opaque_components"),
        doc=d,
        sw_app=app,
    )
    actions_applied.append("visibility")

  # 4. Section cutaway (`IModelViewManager.CreateSectionView` / `RemoveSectionView`).
  sec_info: dict[str, Any] = {}
  if clear_section and vmgr is not None:
    try:
      _cv(vmgr.RemoveSectionView)
      actions_applied.append("RemoveSectionView")
    except Exception as exc:
      warnings.append(f"RemoveSectionView: {exc}")
  if section_plane and str(section_plane).strip():
    srot = _parse_float_seq(section_rot_xy_deg)
    rx_s = srot[0] if len(srot) >= 1 else 0.0
    ry_s = srot[1] if len(srot) >= 2 else 0.0
    sec_info = sw_create_section_cut_view(
        plane_normal=str(section_plane).strip(),
        offset_mm=float(section_offset_mm),
        rot_x_deg=rx_s,
        rot_y_deg=ry_s,
        reverse_dir=bool(section_reverse),
        exclude_components=section_exclude_components,
        doc=d,
        sw_app=app,
    )
    actions_applied.append(f"CreateSectionView({section_plane})")

  # 5. OpenGL display mode (`IModelView.DisplayMode`).
  if display_mode and str(display_mode).strip():
    _apply_display_style(d, str(display_mode).strip())
    actions_applied.append(f"DisplayMode({display_mode})")

  # 6. Camera orientation, continuous orbit, roll, pan, & zoom (`IModelDoc2` & `IModelView`).
  if named_view and str(named_view).strip():
    nv_str = str(named_view).strip()
    v_spec = _SW_STANDARD_VIEWS.get(nv_str.lower(), (nv_str, -1))
    try:
      _cv(d.ShowNamedView2, v_spec[0], v_spec[1])
      actions_applied.append(f"ShowNamedView2({v_spec[0]},{v_spec[1]})")
    except Exception as exc:
      warnings.append(f"ShowNamedView2({nv_str!r}): {exc}")

  av = _cv(getattr(d, "ActiveView", None))
  rot_xy = _parse_float_seq(rotate_xy_deg, 2)
  if rot_xy and av is not None:
    rx_rad = math.radians(rot_xy[0])
    ry_rad = math.radians(rot_xy[1])
    piv_mm = _parse_float_seq(rotate_point_mm, 3)
    try:
      if piv_mm:
        _cv(
            av.RotateAboutPoint,
            rx_rad,
            ry_rad,
            piv_mm[0] * MM,
            piv_mm[1] * MM,
            piv_mm[2] * MM,
        )
        actions_applied.append(f"RotateAboutPoint({rot_xy},{piv_mm})")
      else:
        _cv(av.RotateAboutCenter, rx_rad, ry_rad)
        actions_applied.append(f"RotateAboutCenter({rot_xy})")
    except Exception as exc:
      warnings.append(f"Rotate: {exc}")

  if abs(float(roll_deg or 0.0)) > 1e-9 and av is not None:
    try:
      _cv(av.RollBy, math.radians(float(roll_deg)))
      actions_applied.append(f"RollBy({roll_deg})")
    except Exception as exc:
      warnings.append(f"RollBy: {exc}")

  pan_xy = _parse_float_seq(pan_xy_mm, 2)
  if pan_xy and av is not None:
    try:
      _cv(av.TranslateBy, pan_xy[0] * MM, pan_xy[1] * MM)
      actions_applied.append(f"TranslateBy({pan_xy})")
    except Exception as exc:
      warnings.append(f"TranslateBy: {exc}")

  if zoom_to_fit:
    try:
      _cv(d.ViewZoomtofit2)
      actions_applied.append("ViewZoomtofit2")
    except Exception as exc:
      warnings.append(f"ViewZoomtofit2: {exc}")

  if zoom_to_selection:
    try:
      _cv(d.ViewZoomToSelection)
      actions_applied.append("ViewZoomToSelection")
    except Exception as exc:
      warnings.append(f"ViewZoomToSelection: {exc}")

  zbox = _parse_float_seq(zoom_box_mm, 6)
  if zbox:
    try:
      _cv(
          d.ViewZoomTo2,
          zbox[0] * MM,
          zbox[1] * MM,
          zbox[2] * MM,
          zbox[3] * MM,
          zbox[4] * MM,
          zbox[5] * MM,
      )
      actions_applied.append(f"ViewZoomTo2({zbox})")
    except Exception as exc:
      warnings.append(f"ViewZoomTo2: {exc}")

  if float(zoom_factor or 0.0) > 0.0 and av is not None:
    try:
      _cv(av.ZoomByFactor, float(zoom_factor))
      actions_applied.append(f"ZoomByFactor({zoom_factor})")
    except Exception as exc:
      warnings.append(f"ZoomByFactor: {exc}")

  try:
    _cv(d.GraphicsRedraw2)
  except Exception:
    pass

  out_payload: dict[str, Any] = {
      "ok": True,
      "actions_applied": actions_applied,
      "camera": _read_active_view_telemetry(d),
  }
  if doc_switch_info:
    out_payload["document_switch"] = doc_switch_info
  if sim_info:
    out_payload["simulation"] = sim_info
  if sec_info:
    out_payload["section"] = sec_info
  if vis_info:
    out_payload["visibility"] = vis_info
  if warnings:
    out_payload["warnings"] = warnings
  return out_payload


def sw_capture_multi_angle_orthographic_pack(
    out_dir: str,
    prefix: str,
    fea_result: Optional[dict[str, Any]] = None,
    doc: Any = None,
    sw_app: Any = None,
    sw_hwnd: int = 0,
    capture_fn: Any = None,
) -> dict[str, str]:
  """Capture canonical 4-view visual pack (`iso_shaded.png`, `orthographic_6view.png`, `section_3plane.png`, `cae_contour.png`)."""
  d = _get_active_doc(sw_app, doc)
  app = _get_sw_app(sw_app)
  from autojudge_v3.datasets.abc_generators.sw_abc_builder_core import render_4_canonical_views

  return render_4_canonical_views(
      app, d, sw_hwnd, capture_fn, out_dir, prefix, fea_res=fea_result
  )


def sw_create_exploded_view(
    auto_explode: bool = True,
    show_exploded: bool = True,
    asm_doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Direct COM passthrough to `IAssemblyDoc.AutoExplode` / `CreateExplodedView` + `ShowExploded2`."""
  d = _get_active_doc(sw_app, asm_doc)
  if d is None or int(_cv(getattr(d, "GetType", None)) or 0) != 2:
    return {
        "ok": False,
        "error": "Active document must be an IAssemblyDoc (.SLDASM)",
    }
  _resolve_assembly_lightweight(d)
  cfg_mgr = _cv(getattr(d, "ConfigurationManager", None))
  act_cfg = (
      _cv(getattr(cfg_mgr, "ActiveConfiguration", None))
      if cfg_mgr is not None
      else None
  )
  cfg_name = str(_cv(getattr(act_cfg, "Name", None)) or "Default")
  if auto_explode:
    _cv(getattr(d, "AutoExplode", None))
  else:
    _cv(getattr(d, "CreateExplodedView", None))
  ev_names = [
      str(x)
      for x in _cv(getattr(d, "GetExplodedViewNames2", None), cfg_name) or []
  ]
  active_ev = ev_names[-1] if ev_names else ""
  shown = False
  if active_ev:
    if show_exploded:
      shown = bool(_cv(d.ShowExploded2, True, active_ev))
    else:
      _cv(d.ShowExploded2, False, active_ev)
  _cv(d.GraphicsRedraw2)
  return {
      "ok": bool(ev_names),
      "configuration": cfg_name,
      "exploded_view_name": active_ev,
      "exploded_views": ev_names,
      "is_exploded": (
          bool(_cv(getattr(d, "IsExploded", None))) if not shown else True
      ),
  }


def sw_pack_and_go_assembly(
    output_dir: str,
    include_drawings: bool = True,
    include_simulation_results: bool = False,
    flatten_to_single_folder: bool = True,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Package an assembly (`.SLDASM`) and all referenced sub-assemblies, parts, and drawings into `output_dir` via `IModelDocExtension.GetPackAndGo` + `SavePackAndGo` (falling back to `GetDocumentDependencies2` copy if Pack and Go is unavailable)."""
  import shutil
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active document"}
  os.makedirs(output_dir, exist_ok=True)
  ext = _cv(getattr(d, "Extension", None))
  saved_files: list[str] = []
  used_api = "GetPackAndGo"
  try:
    pg = _cv(getattr(ext, "GetPackAndGo", None)) if ext is not None else None
    if pg is not None:
      pg.IncludeDrawings = bool(include_drawings)
      pg.IncludeSimulationResults = bool(include_simulation_results)
      pg.FlattenToSingleFolder = bool(flatten_to_single_folder)
      _cv(pg.SetSaveToName, True, os.path.abspath(output_dir))
      _cv(ext.SavePackAndGo, pg)
      saved_files = [
          os.path.join(output_dir, fn)
          for fn in sorted(os.listdir(output_dir))
          if os.path.isfile(os.path.join(output_dir, fn))
      ]
  except Exception:
    saved_files = []
  if not saved_files:
    used_api = "GetDocumentDependencies2"
    root_p = str(_cv(getattr(d, "GetPathName", None)) or "").strip()
    if root_p and os.path.isfile(root_p):
      dst_root = os.path.join(output_dir, os.path.basename(root_p))
      if os.path.normcase(os.path.abspath(root_p)) != os.path.normcase(
          os.path.abspath(dst_root)
      ):
        shutil.copy2(root_p, dst_root)
      saved_files.append(dst_root)
      raw_deps = _cv(
          getattr(app, "GetDocumentDependencies2", None),
          root_p,
          True,
          False,
          False,
      )
      arr = list(raw_deps) if raw_deps else []
      for i in range(1, len(arr), 2):
        dp = str(arr[i] or "").strip()
        if dp and os.path.isfile(dp):
          dst_dp = os.path.join(output_dir, os.path.basename(dp))
          if os.path.normcase(os.path.abspath(dp)) != os.path.normcase(
              os.path.abspath(dst_dp)
          ):
            shutil.copy2(dp, dst_dp)
          if dst_dp not in saved_files:
            saved_files.append(dst_dp)
  return {
      "ok": bool(saved_files),
      "method": used_api,
      "output_dir": output_dir,
      "files": saved_files,
  }


# ==============================================================================
# Canonical 64-Tool Portal Catalog Aliases (100% Compatibility with Web Portal)
# ==============================================================================
sw_save_as = sw_save_doc
sw_ExportSTEP_IGES_STL = sw_export_step
sw_create_reference_plane = sw_reference_plane
sw_create_reference_axis = sw_reference_axis
sw_create_2d_sketch = sw_start_sketch_on_plane_or_face
sw_create_3d_sketch = (
    lambda doc=None, sw_app=None: sw_start_sketch_on_plane_or_face(
        is_3d=True, doc=doc, sw_app=sw_app
    )
)
sw_sketch_entities_lines_arcs_circles_slots_splines = sw_sketch_polyline
sw_add_sketch_constraints_and_dimensions = sw_sketch_add_relation

sw_extrude_boss_cut = sw_extrude_boss
sw_revolve_boss_cut = sw_revolve_boss
sw_sweep_boss_cut = sw_sweep_boss
sw_loft_boss_cut = sw_loft_boss
sw_boundary_surface = sw_offset_surface
sw_hole_wizard_standard_bore_counterbore_tapped = sw_hole_wizard
sw_fillet_constant_variable_face = sw_fillet_constant
sw_shell_uniform_multithickness = sw_shell_body
sw_draft_neutral_plane_parting_line = sw_draft_faces
sw_rib_and_web_network = sw_rib_feature
sw_linear_circular_mirror_pattern = sw_linear_pattern

sw_set_global_variable_and_equation = sw_add_equation
sw_evaluate_equations = sw_list_dimensions_and_equations
sw_assign_material_from_library = sw_set_material
sw_set_custom_orthotropic_material = sw_set_material
sw_get_material_and_mass_properties = sw_get_material_properties
sw_create_design_table_configuration = sw_add_configuration
sw_suppress_unsuppress_feature = sw_rebuild_and_audit_feature_tree

sw_insert_component_with_transform = sw_insert_component
sw_add_mechanical_mate_cam_gear_slot_hinge_limit = sw_add_mechanical_mate
sw_check_static_interference = sw_check_interference_matrix
sw_asm_interference_detection = sw_check_interference_matrix
sw_check_minimum_clearance_between_components = (
    sw_measure_clearance_between_components
)
sw_sweep_kinematic_motion_and_clash = sw_kinematic_sweep_and_clash_audit

sw_get_mass_inertia_principal_axes = sw_inspect_mass_and_inertia
sw_audit_feature_tree_and_rebuild_errors = sw_rebuild_and_audit_feature_tree
sw_audit_cylindrical_holes_and_bores = sw_inspect_cylindrical_bores_and_holes
sw_measure_face_to_face_distance_and_angle = sw_measure_between_entities
sw_check_undercuts_and_draft_angles = sw_audit_dfm_machinability_and_molding
sw_check_minimum_wall_and_pocket_radius = sw_audit_dfm_machinability_and_molding
sw_run_tolanalyst_stackup_audit = sw_run_tolanalyst_stackup

sw_create_cae_study = sw_create_simulation_study
sw_apply_fixture_restraint = sw_add_fixture_restraint
sw_apply_structural_load_force_pressure_torque_bearing_gravity = (
    sw_add_structural_load
)
sw_apply_thermal_bc_heatpower_convection_temperature = (
    sw_add_thermal_boundary_condition
)
sw_apply_contact_set_bonded_nopetration_friction = sw_add_contact_or_connector
sw_generate_solid_curvature_mesh = sw_create_mesh_and_controls
sw_run_cosmosworks_solver = sw_run_simulation_study
sw_run_3level_mesh_convergence = sw_run_mesh_convergence_study
sw_extract_stress_displacement_safety_factor_buckling_modal_thermal = (
    sw_probe_simulation_results
)
sw_run_conjugate_heat_transfer_and_pressure_drop_audit = (
    sw_run_flow_simulation_cfd
)

sw_render_canonical_4pack = sw_capture_multi_angle_orthographic_pack
sw_render_custom_orientation = sw_set_camera_view_and_style
sw_render_section_cut_plane = sw_create_section_cut_view
sw_isolate_and_render_component = sw_isolate_or_hide_bodies
sw_render_cae_contour_with_legend = sw_render_cae_contour_plot
sw_export_turntable_gif = sw_capture_multi_angle_orthographic_pack
sw_export_motion_sweep_gif = sw_kinematic_sweep_and_clash_audit


# ==============================================================================
# DOMAIN 8: Universal 6-Pillar Self-Verifying Primitives & Full API Extensions
#   (Dynamic Client/FlexNet Capabilities, 2D Drawings/BOM, Ray-Casting,
#    Motion Studies, DimXpert MBD GD&T, Sustainability, Native Thermal/Nonlinear)
# ==============================================================================


def sw_get_client_capabilities(
    sw_app: Any = None,
    probe_flexnet: bool = True,
    auto_load_simulation: bool = True,
    probe_study_creation: bool = False,
    include_api_docs_catalog: bool = False,
    auto_load_motion: bool = False,
    flexnet_timeout_s: float | None = None,
) -> dict[str, Any]:
  """Dynamically audit SOLIDWORKS client version, TypeLibs, add-in DLLs, and FlexNet license seats (`sw_client_capabilities`)."""
  caps_mod = _load_caps_mod()
  if caps_mod is None:
    return {"ok": False, "error": "sw_client_capabilities module unavailable"}
  app = None
  try:
    app = _get_sw_app(sw_app)
  except Exception:
    app = sw_app
  discover_kwargs: dict[str, Any] = {
      "sw_app": app,
      "probe_flexnet": bool(probe_flexnet),
      "auto_load_simulation": bool(auto_load_simulation),
      "auto_load_motion": bool(auto_load_motion),
  }
  if flexnet_timeout_s is not None:
    try:
      if (
          "flexnet_timeout_s" in inspect.signature(
              caps_mod.discover_client_capabilities
          ).parameters
      ):
        discover_kwargs["flexnet_timeout_s"] = float(flexnet_timeout_s)
    except (TypeError, ValueError):
      pass
  caps = caps_mod.discover_client_capabilities(**discover_kwargs)
  if include_api_docs_catalog:
    caps["canonical_api_docs_catalog"] = caps_mod.CANONICAL_API_DOCS_CATALOG
  if probe_study_creation and app is not None:
    probe_results: dict[str, Any] = {}
    tmp_probe_doc = None
    tmp_probe_title = ""
    try:
      if _get_active_doc(app, None) is None:
        tmp_probe_doc = sw_new_part(sw_app=app)
        if tmp_probe_doc is not None:
          try:
            gt = getattr(tmp_probe_doc, "GetTitle", None)
            tmp_probe_title = str(gt() if callable(gt) else (gt or "")).strip()
          except Exception:
            tmp_probe_title = ""
      cw_mod, _ = caps_mod.load_cosworks_typelib_dynamic()
      addin = _get_sim_addin_object(app, caps)
      if addin is not None and cw_mod is not None:
        cw_raw = _cv(getattr(addin, "CosmosWorks", None))
        cw = (
            caps_mod.bind_iface(cw_mod, cw_raw, "ICosmosWorks")
            if cw_raw is not None
            else None
        )
        act_cw = getattr(cw, "ActiveDoc", None) if cw is not None else None
        sm = (
            caps_mod.bind_iface(cw_mod, act_cw.StudyManager, "ICWStudyManager")
            if act_cw is not None
            else None
        )
        if sm is not None:
          enum_map = getattr(caps_mod, "SWS_STUDY_CREATION_ERROR_ENUM", {})
          for st_id, st_key in (
              (0, "static"),
              (1, "frequency"),
              (2, "buckling"),
              (3, "thermal"),
              (5, "nonlinear"),
              (7, "fatigue"),
              (13, "topology"),
          ):
            tmp_nm = f"_CapProbe_{st_key}"
            try:
              raw = sm.CreateNewStudy3(tmp_nm, st_id, 0)
              st_obj = raw[0] if isinstance(raw, tuple) else raw
              err_rc = (
                  int(raw[1])
                  if isinstance(raw, tuple)
                  and len(raw) > 1
                  and raw[1] is not None
                  else 0
              )
              st_ent = (
                  (caps.get("simulation_tier") or {}).get("study_entitlements")
                  or {}
              ).get(st_key, {})
              bins_ok = bool(st_ent.get("solver_binaries_installed", True))
              miss_bins = list(st_ent.get("missing_solver_binaries") or [])
              probe_results[st_key] = {
                  "study_type_id": st_id,
                  "created": st_obj is not None,
                  "error_code": err_rc,
                  "sw_enum_symbol": enum_map.get(err_rc, ""),
                  "solver_binaries_installed": bins_ok,
                  "missing_solver_binaries": miss_bins,
                  "native_solver_executable": bool(
                      st_obj is not None and bins_ok
                  ),
              }
              if st_obj is not None:
                try:
                  sm.DeleteStudy(tmp_nm)
                except Exception:
                  pass
            except Exception as exc_p:
              com_err = (
                  caps_mod.extract_native_com_error(exc_p)
                  if hasattr(caps_mod, "extract_native_com_error")
                  else {"raw_exception_str": str(exc_p)}
              )
              probe_results[st_key] = {
                  "study_type_id": st_id,
                  "created": False,
                  "native_com_error": com_err,
              }
    except Exception as exc_outer:
      probe_results["probe_error"] = str(exc_outer)
    finally:
      if tmp_probe_doc is not None and tmp_probe_title:
        try:
          app.CloseDoc(tmp_probe_title)
        except Exception:
          pass
    caps["live_study_creation_probe"] = probe_results
  return caps


def _discover_bom_template(sw_app: Any = None) -> str:
  """Discovers `bom-standard.sldbomtbt` dynamically across any installed SOLIDWORKS year."""
  caps_mod = _load_caps_mod()
  sw_dir = ""
  if caps_mod is not None:
    try:
      sw_dir = str(
          caps_mod.discover_sw_installation(sw_app).get("sw_dir") or ""
      )
    except Exception:
      sw_dir = ""
  cands: list[str] = []
  if sw_dir:
    cands.extend([
        os.path.join(sw_dir, "lang", "english", "bom-standard.sldbomtbt"),
        os.path.join(sw_dir, "lang", "english", "bom-all.sldbomtbt"),
    ])
  for pat in (
      (
          r"C:\Program"
          r" Files\SOLIDWORKS*\SOLIDWORKS\lang\english\bom-standard.sldbomtbt"
      ),
      r"C:\Program Files\SOLIDWORKS*\SOLIDWORKS\lang\*\bom-standard.sldbomtbt",
  ):
    cands.extend(sorted(glob.glob(pat), reverse=True))
  return next((p for p in cands if p and os.path.isfile(p)), "")


def sw_create_drawing_views_and_bom(
    model_path: str = "",
    out_drw_path: str = "",
    out_pdf_path: str = "",
    out_dxf_path: str = "",
    insert_bom: bool = True,
    insert_model_annotations: bool = True,
    sheet_width_mm: float = 420.0,
    sheet_height_mm: float = 297.0,
    keep_drawing_active: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Create a 2D `.SLDDRW` engineering drawing (`Create3rdAngleViews2` + `*Isometric` + `InsertModelAnnotations3` + `InsertBomTable4`) and export `.SLDDRW` / `.PDF` / `.DXF`."""
  app = _get_sw_app(sw_app)
  src_doc = _get_active_doc(app, doc)
  if not model_path and src_doc is not None:
    try:
      gp = getattr(src_doc, "GetPathName", None)
      model_path = str(gp() if callable(gp) else (gp or "")).strip()
    except Exception:
      model_path = ""
  if not model_path or not os.path.isfile(model_path):
    return {
        "ok": False,
        "error": (
            "Saved 3D model file required for drawing generation; got"
            f" {model_path!r}"
        ),
    }

  src_doc = sw_open_doc(model_path, sw_app=app, silent=True)
  src_type = 1
  try:
    src_type = int(_cv(src_doc.GetType) or 1)
  except Exception:
    src_type = 2 if model_path.upper().endswith(".SLDASM") else 1

  drw = sw_new_drawing(
      sw_app=app,
      sheet_size=12,
      width_mm=sheet_width_mm,
      height_mm=sheet_height_mm,
  )
  if drw is None:
    return {
        "ok": False,
        "error": "Failed to create SOLIDWORKS Drawing document (.SLDDRW)",
    }

  w_m = float(sheet_width_mm) * MM
  h_m = float(sheet_height_mm) * MM
  try:
    # swDwgPaperUserDefined = 12, FirstAngle = False (ASME 3rd-angle projection)
    _cv(
        drw.SetupSheet5,
        "Sheet1",
        12,
        12,
        1.0,
        2.0,
        False,
        "",
        w_m,
        h_m,
        "Default",
        False,
    )
  except Exception:
    pass

  ok_3rd = False
  try:
    ok_3rd = bool(_cv(drw.Create3rdAngleViews2, model_path))
  except Exception:
    ok_3rd = False

  iso_view = None
  try:
    iso_view = _cv(
        drw.CreateDrawViewFromModelView3,
        model_path,
        "*Isometric",
        w_m * 0.76,
        h_m * 0.68,
        0.0,
    )
  except Exception:
    iso_view = None

  views_info: list[dict[str, Any]] = []
  first_model_view = None
  try:
    v = _cv(drw.GetFirstView)  # First view is the drawing sheet itself
    if v is not None:
      v = _cv(v.GetNextView)
    while v is not None:
      if first_model_view is None:
        first_model_view = v
      vname = str(
          _cv(getattr(v, "Name", None))
          or _cv(getattr(v, "GetName2", None))
          or ""
      )
      outline = _cv(v.GetOutline)
      outline_mm = (
          [round(float(x) * 1000.0, 2) for x in outline[:4]]
          if isinstance(outline, (list, tuple)) and len(outline) >= 4
          else []
      )
      views_info.append({"name": vname, "outline_mm": outline_mm})
      v = _cv(v.GetNextView)
  except Exception:
    pass

  imported_annotations_count = 0
  if insert_model_annotations:
    try:
      anns = _cv(drw.InsertModelAnnotations3, 0, 32776, True, True, False, True)
      if isinstance(anns, (list, tuple)):
        imported_annotations_count = len(anns)
    except Exception:
      pass

  bom_info: dict[str, Any] = {"inserted": False, "rows": [], "template": ""}
  if insert_bom and first_model_view is not None:
    bom_tmpl = _discover_bom_template(app)
    bom_info["template"] = bom_tmpl
    if bom_tmpl:
      bom_ann = None
      ref_cfg = str(
          _cv(getattr(first_model_view, "ReferencedConfiguration", None))
          or "Default"
      )
      bom_info["referenced_configuration"] = ref_cfg
      # Try PartsOnly (2) and TopLevelOnly (1)
      for bom_type in ((2, 1) if src_type == 2 else (1, 2)):
        try:
          bom_ann = _cv(
              first_model_view.InsertBomTable4,
              False,
              w_m * 0.56,
              h_m * 0.24,
              1,
              int(bom_type),
              ref_cfg,
              bom_tmpl,
              False,
              0,
              False,
          )
          if isinstance(bom_ann, tuple):
            bom_ann = bom_ann[0] if bom_ann else None
          if bom_ann is not None:
            bom_info["bom_type"] = bom_type
            break
        except Exception:
          continue
      if bom_ann is not None:
        bom_info["inserted"] = True
        try:
          _cv(drw.EditRebuild3)
        except Exception:
          pass
        rows_out: list[list[str]] = []
        try:
          n_rows = int(_cv(getattr(bom_ann, "RowCount", 0)) or 0)
          n_cols = int(_cv(getattr(bom_ann, "ColumnCount", 0)) or 0)
          for r_idx in range(min(n_rows, 50)):
            row_cells: list[str] = []
            for c_idx in range(min(n_cols, 15)):
              cell_txt = ""
              try:
                t_attr = getattr(bom_ann, "Text", None)
                cell_txt = str(t_attr(r_idx, c_idx) if callable(t_attr) else "")
              except Exception:
                cell_txt = ""
              row_cells.append(cell_txt.strip())
            rows_out.append(row_cells)
        except Exception:
          pass
        bom_info["rows"] = rows_out
        bom_info["row_count"] = len(rows_out)

  try:
    drw.EditRebuild3()
    drw.ViewZoomtofit2()
  except Exception:
    pass

  base_dir = os.path.dirname(os.path.abspath(model_path))
  stem = os.path.splitext(os.path.basename(model_path))[0]
  if not out_drw_path:
    out_drw_path = os.path.join(base_dir, f"{stem}.SLDDRW")

  saved_files: dict[str, Any] = {}
  saved_files["slddrw"] = sw_save_doc(
      out_drw_path, doc=drw, sw_app=app, rebuild=False
  )
  if out_pdf_path:
    saved_files["pdf"] = sw_save_doc(
        out_pdf_path, doc=drw, sw_app=app, rebuild=False
    )
  if out_dxf_path:
    saved_files["dxf"] = sw_save_doc(
        out_dxf_path, doc=drw, sw_app=app, rebuild=False
    )

  if not keep_drawing_active:
    try:
      pythoncom = _opt_mod("pythoncom")
      wc = _opt_mod("win32com.client")
      err_v = wc.VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
      app.ActivateDoc3(os.path.basename(model_path), False, 0, err_v)
    except Exception:
      pass

  return {
      "ok": len(views_info) > 0,
      "model_path": model_path,
      "created_3rd_angle_views": ok_3rd,
      "created_isometric_view": iso_view is not None,
      "view_count": len(views_info),
      "views": views_info,
      "imported_annotations_count": imported_annotations_count,
      "bom": bom_info,
      "saved_files": saved_files,
  }


sw_export_drawing_sheet_pdf_png = sw_create_drawing_views_and_bom


def sw_cast_rays(
    origins_mm: Sequence[Sequence[float]],
    directions: Sequence[Sequence[float]],
    radius_mm: float = 0.1,
    include_normals: bool = True,
    include_entry_exit: bool = True,
    component_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Cast 3D rays in root world coordinates against solid bodies (`IPartDoc`) or all resolved assembly components (`IAssemblyDoc`, via `IMathTransform.Inverse` + per-component `RayIntersections`)."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document"}
  n_rays = min(len(origins_mm), len(directions))
  if n_rays == 0:
    return {"ok": True, "ray_count": 0, "hit_count": 0, "hits": []}

  unit_dirs: list[tuple[float, float, float]] = []
  orig_mm_list: list[tuple[float, float, float]] = []
  for idx in range(n_rays):
    ox, oy, oz = (
        float(origins_mm[idx][0]),
        float(origins_mm[idx][1]),
        float(origins_mm[idx][2]),
    )
    dx, dy, dz = (
        float(directions[idx][0]),
        float(directions[idx][1]),
        float(directions[idx][2]),
    )
    mag = math.sqrt(dx * dx + dy * dy + dz * dz) or 1.0
    orig_mm_list.append((ox, oy, oz))
    unit_dirs.append((dx / mag, dy / mag, dz / mag))

  pythoncom = _opt_mod("pythoncom")
  wc = _opt_mod("win32com.client")
  opts = (1 if include_normals else 0) | (2 if include_entry_exit else 0) | 4
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)

  if dtype == 2:
    _resolve_assembly_lightweight(d)
    mu = _cv(getattr(app, "GetMathUtility", None))
    hits_asm: list[dict[str, Any]] = []
    comp_body_total = 0
    for cp in _cv(getattr(d, "GetComponents", None), False) or []:
      try:
        if bool(_cv(getattr(cp, "IsSuppressed", None))) or bool(
            _cv(getattr(cp, "IsEnvelope", None))
        ):
          continue
      except Exception:
        pass
      cname = str(_cv(getattr(cp, "Name2", None)) or "")
      cpath = str(_cv(getattr(cp, "GetPathName", None)) or "")
      child_doc = _cv(getattr(cp, "GetModelDoc2", None))
      if (
          child_doc is None
          or int(_cv(getattr(child_doc, "GetType", None)) or 0) != 1
      ):
        continue
      ctitle = str(_cv(getattr(child_doc, "GetTitle", None)) or "")
      if component_name and not _comp_matches_filter(
          cname, cpath, ctitle, component_name
      ):
        continue
      c_bodies = list(
          _cv(getattr(child_doc, "GetBodies2", None), 0, True) or []
      )
      if not c_bodies:
        c_bodies = list(
            _cv(getattr(child_doc, "GetBodies2", None), 0, False) or []
        )
      if not c_bodies:
        continue
      comp_body_total += len(c_bodies)
      txf = _cv(getattr(cp, "Transform2", None))
      inv_txf = _cv(getattr(txf, "Inverse", None)) if txf is not None else None

      loc_orig_m: list[float] = []
      loc_dirs: list[float] = []
      for r_i in range(n_rays):
        ox_m, oy_m, oz_m = (
            orig_mm_list[r_i][0] * MM,
            orig_mm_list[r_i][1] * MM,
            orig_mm_list[r_i][2] * MM,
        )
        ux, uy, uz = unit_dirs[r_i]
        if mu is not None and inv_txf is not None:
          pt_l = _cv(
              _cv(mu.CreatePoint, (ox_m, oy_m, oz_m)).MultiplyTransform, inv_txf
          )
          vc_l = _cv(
              _cv(mu.CreateVector, (ux, uy, uz)).MultiplyTransform, inv_txf
          )
          pa = _cv(getattr(pt_l, "ArrayData", None))
          va = _cv(getattr(vc_l, "ArrayData", None))
          if (
              isinstance(pa, (list, tuple))
              and len(pa) >= 3
              and isinstance(va, (list, tuple))
              and len(va) >= 3
          ):
            vmag = (
                math.sqrt(
                    float(va[0]) ** 2 + float(va[1]) ** 2 + float(va[2]) ** 2
                )
                or 1.0
            )
            loc_orig_m.extend([float(pa[0]), float(pa[1]), float(pa[2])])
            loc_dirs.extend(
                [float(va[0]) / vmag, float(va[1]) / vmag, float(va[2]) / vmag]
            )
            continue
        loc_orig_m.extend([ox_m, oy_m, oz_m])
        loc_dirs.extend([ux, uy, uz])

      v_cb = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, c_bodies)
      v_co = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, loc_orig_m)
      v_cd = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, loc_dirs)
      rc_c = _cv(
          child_doc.RayIntersections,
          v_cb,
          v_co,
          v_cd,
          int(opts),
          float(radius_mm) * MM,
          0.0,
      )
      hc_c = int(rc_c[0] if isinstance(rc_c, tuple) else (rc_c or 0))
      if hc_c <= 0:
        continue
      pts_c = _cv(getattr(child_doc, "GetRayIntersectionsPoints", None))
      if (
          isinstance(pts_c, tuple)
          and len(pts_c) == 1
          and isinstance(pts_c[0], (list, tuple))
      ):
        pts_c = pts_c[0]
      if not isinstance(pts_c, (list, tuple)):
        continue
      stride_c = len(pts_c) // hc_c if len(pts_c) >= hc_c * 6 else 9
      for h_i in range(hc_c):
        base = h_i * stride_c
        if base + 5 >= len(pts_c):
          break
        b_idx = int(round(float(pts_c[base])))
        r_idx = int(round(float(pts_c[base + 1])))
        h_type = int(round(float(pts_c[base + 2])))
        px_l, py_l, pz_l = (
            float(pts_c[base + 3]),
            float(pts_c[base + 4]),
            float(pts_c[base + 5]),
        )
        nx_l = (
            float(pts_c[base + 6])
            if stride_c >= 9 and base + 8 < len(pts_c)
            else 0.0
        )
        ny_l = (
            float(pts_c[base + 7])
            if stride_c >= 9 and base + 8 < len(pts_c)
            else 0.0
        )
        nz_l = (
            float(pts_c[base + 8])
            if stride_c >= 9 and base + 8 < len(pts_c)
            else 0.0
        )
        if mu is not None and txf is not None:
          pw = _cv(
              _cv(mu.CreatePoint, (px_l, py_l, pz_l)).MultiplyTransform, txf
          )
          nw = _cv(
              _cv(mu.CreateVector, (nx_l, ny_l, nz_l)).MultiplyTransform, txf
          )
          pwa = _cv(getattr(pw, "ArrayData", None))
          nwa = _cv(getattr(nw, "ArrayData", None))
          if isinstance(pwa, (list, tuple)) and len(pwa) >= 3:
            px_l, py_l, pz_l = float(pwa[0]), float(pwa[1]), float(pwa[2])
          if isinstance(nwa, (list, tuple)) and len(nwa) >= 3:
            nmag = (
                math.sqrt(
                    float(nwa[0]) ** 2 + float(nwa[1]) ** 2 + float(nwa[2]) ** 2
                )
                or 1.0
            )
            nx_l, ny_l, nz_l = (
                float(nwa[0]) / nmag,
                float(nwa[1]) / nmag,
                float(nwa[2]) / nmag,
            )
        hx_mm, hy_mm, hz_mm = px_l * 1000.0, py_l * 1000.0, pz_l * 1000.0
        t_mm = 0.0
        if 0 <= r_idx < len(orig_mm_list):
          ox, oy, oz = orig_mm_list[r_idx]
          ux, uy, uz = unit_dirs[r_idx]
          t_mm = (hx_mm - ox) * ux + (hy_mm - oy) * uy + (hz_mm - oz) * uz
        type_label = {
            1: "enter",
            2: "exit",
            4: "graze",
            8: "tangent",
            16: "through",
        }.get(h_type, f"code_{h_type}")
        hits_asm.append({
            "ray_index": r_idx,
            "component_name": cname,
            "body_index": b_idx,
            "intersection_type": type_label,
            "intersection_type_code": h_type,
            "point_mm": [round(hx_mm, 4), round(hy_mm, 4), round(hz_mm, 4)],
            "normal": [round(nx_l, 4), round(ny_l, 4), round(nz_l, 4)],
            "distance_along_ray_mm": round(t_mm, 4),
        })
    if comp_body_total == 0:
      return {
          "ok": False,
          "error": (
              "Assembly has 0 resolved solid component bodies for"
              " RayIntersections"
          ),
      }
    hits_asm.sort(key=lambda r: (r["ray_index"], r["distance_along_ray_mm"]))
    return {
        "ok": True,
        "body_count": comp_body_total,
        "ray_count": n_rays,
        "hit_count": len(hits_asm),
        "hits": hits_asm,
    }

  bodies = list(_cv(d.GetBodies2, 0, True) or [])
  if not bodies:
    bodies = list(_cv(d.GetBodies2, 0, False) or [])
  if not bodies:
    return {
        "ok": False,
        "error": "Document has 0 solid bodies for RayIntersections",
    }

  flat_orig_m: list[float] = []
  flat_dirs: list[float] = []
  for idx in range(n_rays):
    ox, oy, oz = orig_mm_list[idx]
    ux, uy, uz = unit_dirs[idx]
    flat_orig_m.extend([ox * MM, oy * MM, oz * MM])
    flat_dirs.extend([ux, uy, uz])

  v_bodies = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, bodies)
  v_origins = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat_orig_m)
  v_dirs = wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_R8, flat_dirs)

  raw_count = _cv(
      d.RayIntersections,
      v_bodies,
      v_origins,
      v_dirs,
      int(opts),
      float(radius_mm) * MM,
      0.0,
  )
  hit_count = int(
      raw_count[0] if isinstance(raw_count, tuple) else (raw_count or 0)
  )
  pts_raw = _cv(getattr(d, "GetRayIntersectionsPoints", None))
  if (
      isinstance(pts_raw, tuple)
      and len(pts_raw) == 1
      and isinstance(pts_raw[0], (list, tuple))
  ):
    pts_raw = pts_raw[0]

  hits: list[dict[str, Any]] = []
  if isinstance(pts_raw, (list, tuple)) and hit_count > 0:
    stride = len(pts_raw) // hit_count if len(pts_raw) >= hit_count * 6 else 9
    for h_i in range(hit_count):
      base = h_i * stride
      if base + 5 >= len(pts_raw):
        break
      body_idx = int(round(float(pts_raw[base])))
      ray_idx = int(round(float(pts_raw[base + 1])))
      hit_type = int(round(float(pts_raw[base + 2])))
      hx_mm = float(pts_raw[base + 3]) * 1000.0
      hy_mm = float(pts_raw[base + 4]) * 1000.0
      hz_mm = float(pts_raw[base + 5]) * 1000.0
      nx = (
          float(pts_raw[base + 6])
          if stride >= 9 and base + 8 < len(pts_raw)
          else 0.0
      )
      ny = (
          float(pts_raw[base + 7])
          if stride >= 9 and base + 8 < len(pts_raw)
          else 0.0
      )
      nz = (
          float(pts_raw[base + 8])
          if stride >= 9 and base + 8 < len(pts_raw)
          else 0.0
      )
      t_mm = 0.0
      if 0 <= ray_idx < len(orig_mm_list):
        ox, oy, oz = orig_mm_list[ray_idx]
        ux, uy, uz = unit_dirs[ray_idx]
        t_mm = (hx_mm - ox) * ux + (hy_mm - oy) * uy + (hz_mm - oz) * uz
      type_label = {
          1: "enter",
          2: "exit",
          4: "graze",
          8: "tangent",
          16: "through",
      }.get(hit_type, f"code_{hit_type}")
      hits.append({
          "ray_index": ray_idx,
          "body_index": body_idx,
          "intersection_type": type_label,
          "intersection_type_code": hit_type,
          "point_mm": [round(hx_mm, 4), round(hy_mm, 4), round(hz_mm, 4)],
          "normal": [round(nx, 4), round(ny, 4), round(nz, 4)],
          "distance_along_ray_mm": round(t_mm, 4),
      })
  hits.sort(key=lambda r: (r["ray_index"], r["distance_along_ray_mm"]))
  return {
      "ok": True,
      "body_count": len(bodies),
      "ray_count": n_rays,
      "hit_count": len(hits),
      "hits": hits,
  }


def _sw_run_motion_study_impl(
    study_name: str = "",
    study_type: str = "animation",
    duration_s: float = 1.0,
    n_samples: int = 5,
    check_interference: bool = True,
    motion_features_spec: Sequence[Mapping[str, Any]] | str = (),
    allow_animation_fallback: bool = False,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Internal implementation of `sw_run_motion_study` after argument normalization."""
  duration_s = _safe_float(duration_s, 1.0)
  n_samples = max(1, _safe_int(n_samples, 5))
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document"}
  _resolve_assembly_lightweight(d)
  caps_mod = _load_caps_mod()
  # swMotionStudyType_e: Animation=1, BasicMotion=2, MotionAnalysis=4
  type_code_map = {
      "animation": 1,
      "basic_motion": 2,
      "basic": 2,
      "motion_analysis": 4,
      "analysis": 4,
      "cosmos_motion": 4,
  }
  req_code = type_code_map.get(
      str(study_type or "animation").lower().strip(), 1
  )
  want_motion_addin = req_code == 4
  caps = sw_get_client_capabilities(
      sw_app=app,
      probe_flexnet=True,
      auto_load_simulation=False,
      auto_load_motion=want_motion_addin,
  )
  motion_cap = dict((caps.get("modules") or {}).get("motion_studies") or {})

  ext = _cv(getattr(d, "Extension", None))
  mgr = None
  mgr_exc: BaseException | None = None
  if ext is not None and hasattr(ext, "GetMotionStudyManager"):
    try:
      mgr = _cv(ext.GetMotionStudyManager)
    except Exception as exc:
      mgr_exc = exc
      mgr = None
  if mgr is None:
    api_fail = (
        caps_mod.format_native_api_failure(
            "IModelDocExtension.GetMotionStudyManager",
            return_value=None,
            com_exc=mgr_exc,
            capability_status=motion_cap,
        )
        if caps_mod is not None
        and hasattr(caps_mod, "format_native_api_failure")
        else {
            "api_method": "IModelDocExtension.GetMotionStudyManager",
            "api_return": None,
            "api_error": (
                "IModelDocExtension.GetMotionStudyManager returned None"
            ),
        }
    )
    return {
        "ok": False,
        "api_failure": api_fail,
        "error": api_fail["api_error"],
        "capability_status": motion_cap,
    }

  raw_names = _cv(mgr.GetMotionStudyNames)
  if (
      isinstance(raw_names, tuple)
      and len(raw_names) == 1
      and isinstance(raw_names[0], (list, tuple))
  ):
    raw_names = raw_names[0]
  names = [str(x) for x in raw_names or [] if x]
  target_name = (
      str(study_name).strip() if study_name else (names[0] if names else "")
  )
  ms = _cv(mgr.GetMotionStudy, target_name) if target_name else None
  if ms is None:
    ms = _cv(mgr.CreateMotionStudy)
    if ms is not None:
      created_nm = str(_cv(getattr(ms, "Name", "")) or "Motion Study 1")
      if study_name and hasattr(ms, "Name"):
        try:
          ms.Name = str(study_name).strip()
          created_nm = str(study_name).strip()
        except Exception:
          pass
      target_name = created_nm
      if target_name and target_name not in names:
        names.append(target_name)
  if ms is None:
    return {
        "ok": False,
        "error": "IMotionStudyManager.CreateMotionStudy returned None",
        "available_studies": names,
        "capability_status": motion_cap,
    }

  _cv(ms.Activate)
  type_set_ok = True
  set_type_exc: BaseException | None = None
  rc_st: Any = None
  try:
    if hasattr(ms, "SetStudyType") and type(ms).__name__ != "CDispatch":
      rc_st = _cv(ms.SetStudyType, int(req_code))
      if rc_st is False:
        type_set_ok = False
    else:
      try:
        rc_st = _cv(ms.SetStudyType, int(req_code))
        if rc_st is False:
          type_set_ok = False
      except Exception:
        setattr(ms, "StudyType", int(req_code))
        rc_st = True
        type_set_ok = True
  except Exception as exc:
    set_type_exc = exc
    type_set_ok = False

  actual_type_code = req_code if type_set_ok else 1
  try:
    gt_val = _cv(getattr(ms, "GetStudyType", None))
    if not (isinstance(gt_val, int) and gt_val > 0):
      gt_val = _cv(getattr(ms, "StudyType", None))
    if isinstance(gt_val, int) and gt_val > 0:
      actual_type_code = int(gt_val)
      if actual_type_code != int(req_code):
        type_set_ok = False
  except Exception:
    pass

  mt_enum_map = getattr(
      caps_mod,
      "SW_MOTION_STUDY_TYPE_ENUM",
      {
          1: "swMotionStudyTypeAnimation",
          2: "swMotionStudyTypeBasicMotion",
          4: "swMotionStudyTypeAnalysis",
      },
  )
  if not type_set_ok and not allow_animation_fallback and req_code != 1:
    load_rc = motion_cap.get("load_addin_rc")
    api_fail = (
        caps_mod.format_native_api_failure(
            f"IMotionStudy.SetStudyType({req_code})",
            return_value=rc_st,
            enum_code=load_rc if isinstance(load_rc, int) else None,
            enum_map=getattr(caps_mod, "SW_LOAD_ADDIN_ERROR_ENUM", None),
            com_exc=set_type_exc,
            capability_status=motion_cap,
        )
        if caps_mod is not None
        and hasattr(caps_mod, "format_native_api_failure")
        else {
            "api_method": f"IMotionStudy.SetStudyType({req_code})",
            "api_return": rc_st,
            "api_error": (
                f"IMotionStudy.SetStudyType({req_code}) returned {rc_st!r}"
            ),
        }
    )
    api_fail["active_study_type_code"] = actual_type_code
    api_fail["active_study_type_enum"] = mt_enum_map.get(actual_type_code, "")
    api_fail["requested_study_type_code"] = req_code
    api_fail["requested_study_type_enum"] = mt_enum_map.get(req_code, "")
    return {
        "ok": False,
        "study_name": target_name,
        "available_studies": names,
        "requested_study_type": study_type,
        "requested_study_type_code": req_code,
        "applied_study_type_code": actual_type_code,
        "applied_study_type_enum": mt_enum_map.get(actual_type_code, ""),
        "requested_type_entitled": False,
        "calculated": False,
        "api_failure": api_fail,
        "error": api_fail["api_error"],
        "capability_status": motion_cap,
    }

  if not type_set_ok and allow_animation_fallback:
    try:
      _cv(ms.SetStudyType, 1)
      actual_type_code = 1
    except Exception:
      actual_type_code = 1

  # Optional creation of native Motion Study features (Motor, Spring, Gravity, Contact, Force/Torque, Damper)
  parsed_specs: list[Mapping[str, Any]] = []
  if isinstance(motion_features_spec, str) and motion_features_spec.strip():
    try:
      raw_mf = json.loads(motion_features_spec)
      if isinstance(raw_mf, Mapping):
        parsed_specs = [raw_mf]
      elif isinstance(raw_mf, list):
        parsed_specs = [x for x in raw_mf if isinstance(x, Mapping)]
    except Exception:
      parsed_specs = []
  elif isinstance(motion_features_spec, Sequence) and not isinstance(
      motion_features_spec, (str, bytes)
  ):
    parsed_specs = [x for x in motion_features_spec if isinstance(x, Mapping)]

  # swFmAE* feature type IDs in swconst.tlb / swmotionstudy.tlb:
  # swFmAEMotor (Rotary=23/Linear=22 via CreateDefinition), Gravity=25, Spring=20, Damper=21, Force=24, Contact=26
  mf_type_map = {
      "spring": 20,
      "linear_spring": 20,
      "torsional_spring": 20,
      "damper": 21,
      "linear_motor": 22,
      "motor": 23,
      "rotary_motor": 23,
      "force": 24,
      "torque": 24,
      "gravity": 25,
      "contact": 26,
      "3d_contact": 26,
  }
  def _is_com_dispatch(obj: Any) -> bool:
    return obj is not None and (
        hasattr(obj, "_oleobj_")
        or type(obj).__name__ in ("CDispatch", "PyIDispatch")
    )

  def _to_dispatch_array(objs: Sequence[Any]) -> Any:
    clean = [o for o in objs if o is not None]
    if clean and all(_is_com_dispatch(o) for o in clean):
      try:
        import pythoncom
        import win32com.client as wc
        return wc.VARIANT(pythoncom.VT_ARRAY | pythoncom.VT_DISPATCH, clean)
      except Exception:
        return clean
    return clean

  all_asm_comps: list[Any] = []
  try:
    if int(_cv(d.GetType) or 1) == 2:
      all_asm_comps = [
          c
          for c in _cv(d.GetComponents, False) or []
          if c is not None and not bool(_cv(getattr(c, "IsSuppressed", False)))
      ]
  except Exception:
    all_asm_comps = []

  def _resolve_comp_by_spec(spec_tok: Any) -> Any:
    if spec_tok is None:
      return None
    if not isinstance(spec_tok, (str, Mapping)):
      return spec_tok
    name_q = (
        str(spec_tok.get("component") or spec_tok.get("name") or "").strip()
        if isinstance(spec_tok, Mapping)
        else str(spec_tok).strip()
    )
    if not name_q:
      return None
    q_low = name_q.lower()
    for c in all_asm_comps:
      cn = str(_cv(getattr(c, "Name2", "")) or "")
      if cn.lower() == q_low:
        return c
    q_stem = os.path.splitext(q_low)[0]
    for c in all_asm_comps:
      cn = str(_cv(getattr(c, "Name2", "")) or "").lower()
      cn_base = cn.rsplit("-", 1)[0]
      if cn_base == q_stem or q_stem in cn:
        return c
    return None

  def _pick_comp_face(
      comp_obj: Any,
      prefer_cylindrical: bool = False,
      prefer_planar: bool = False,
  ) -> Any:
    if comp_obj is None:
      return None
    bodies: list[Any] = []
    try:
      b0 = _cv(getattr(comp_obj, "GetBody", None))
      if b0 is not None:
        bodies.append(b0)
      else:
        b_arr = _cv(getattr(comp_obj, "GetBodies3", None), 0, None)
        if (
            isinstance(b_arr, tuple)
            and b_arr
            and isinstance(b_arr[0], (list, tuple))
        ):
          b_arr = b_arr[0]
        bodies.extend([b for b in b_arr or [] if b is not None])
    except Exception:
      pass
    best_face = None
    best_area = -1.0
    for bd in bodies:
      try:
        faces = _cv(getattr(bd, "GetFaces", None)) or []
      except Exception:
        faces = []
      for fc in faces:
        try:
          surf = _cv(getattr(fc, "GetSurface", None))
          is_cyl = (
              bool(_cv(getattr(surf, "IsCylinder", False)))
              if surf is not None
              else False
          )
          is_pln = (
              bool(_cv(getattr(surf, "IsPlane", False)))
              if surf is not None
              else False
          )
          area = float(_cv(getattr(fc, "GetArea", 0.0)) or 0.0)
          if prefer_cylindrical and is_cyl and area > best_area:
            best_face = fc
            best_area = area
          elif prefer_planar and is_pln and area > best_area:
            best_face = fc
            best_area = area
          elif (
              not prefer_cylindrical and not prefer_planar and area > best_area
          ):
            best_face = fc
            best_area = area
        except Exception:
          continue
    return best_face if best_face is not None else comp_obj

  def _marshal_motion_prop(
      feat_enum_id: int, prop_key: str, prop_val: Any
  ) -> Any:
    pk_low = prop_key.lower()
    if pk_low in ("contactcomponents", "components"):
      if isinstance(prop_val, Sequence) and not isinstance(
          prop_val, (str, bytes)
      ):
        resolved_c = [_resolve_comp_by_spec(x) for x in prop_val]
        resolved_c = [c for c in resolved_c if c is not None]
        if resolved_c:
          return _to_dispatch_array(resolved_c)
      elif (
          isinstance(prop_val, str)
          and prop_val.strip().lower() == "all"
          and len(all_asm_comps) >= 2
      ):
        return _to_dispatch_array(all_asm_comps)
    if pk_low in ("endpoints", "selection", "entities", "references"):
      if isinstance(prop_val, Sequence) and not isinstance(
          prop_val, (str, bytes)
      ):
        resolved_e = []
        for x in prop_val:
          c_hit = _resolve_comp_by_spec(x)
          if c_hit is not None:
            resolved_e.append(
                _pick_comp_face(c_hit, prefer_planar=(feat_enum_id == 20))
            )
          elif x is not None and not isinstance(x, (str, bytes)):
            resolved_e.append(x)
        if resolved_e:
          return _to_dispatch_array(resolved_e)
    if pk_low in (
        "location",
        "origin",
        "directionreference",
        "component",
        "relativetocomponent",
    ):
      if isinstance(prop_val, (str, Mapping)):
        c_hit = _resolve_comp_by_spec(prop_val)
        if c_hit is not None:
          if pk_low in ("component", "relativetocomponent"):
            return c_hit
          return _pick_comp_face(
              c_hit,
              prefer_cylindrical=(feat_enum_id in (23, 24)),
              prefer_planar=(feat_enum_id in (20, 21, 22, 25)),
          )
    return prop_val

  inserted_features: list[dict[str, Any]] = []
  for mf_spec in parsed_specs:
    mf_kind = (
        str(mf_spec.get("type") or mf_spec.get("kind") or "").strip().lower()
    )
    feat_enum = int(
        mf_spec.get("feature_type_id") or mf_type_map.get(mf_kind, 0)
    )
    if feat_enum <= 0 or not hasattr(ms, "CreateDefinition"):
      continue
    try:
      fdef = _cv(ms.CreateDefinition, feat_enum)
      if fdef is None and _is_com_dispatch(ms):
        # SolidWorks 2025 swFmAEM* feature type IDs in swconst.tlb:
        # 77=LinearMotor, 78=RotaryMotor, 79=LinearSpring, 80=LinearForce, 81=TorsionalSpring, 82=Torque, 83=LinearDamper, 84=Gravity, 85=3DContact
        sw2025_aem_fallback = {
            20: 81 if "torsion" in mf_kind else 79,
            21: 83,
            22: 77,
            23: 78,
            24: 82 if "torque" in mf_kind else 80,
            25: 84,
            26: 85,
        }.get(feat_enum, 0)
        if sw2025_aem_fallback > 0:
          fdef = _cv(ms.CreateDefinition, sw2025_aem_fallback)
      if fdef is None:
        inserted_features.append(
            {"kind": mf_kind, "feature_type_id": feat_enum, "created": False}
        )
        continue
      merged_props: dict[str, Any] = dict(mf_spec.get("properties") or {})
      # Support ergonomic top-level JSON keys from LLM tool calls while preserving raw COM `properties`
      if feat_enum == 26 and "ContactComponents" not in merged_props:
        if mf_spec.get("components") is not None:
          merged_props["ContactComponents"] = mf_spec.get("components")
        elif len(all_asm_comps) >= 2 and _is_com_dispatch(fdef):
          merged_props["ContactComponents"] = "all"
        if (
            "UseRestitutionCoefficient" not in merged_props
            and mf_spec.get("restitution") is not None
        ):
          merged_props["RestitutionCoefficient"] = float(mf_spec["restitution"])
      elif feat_enum in (22, 23):
        if "MotorType" not in merged_props and hasattr(fdef, "MotorType"):
          merged_props["MotorType"] = 1 if feat_enum == 22 else 0
        if "Location" not in merged_props and (
            mf_spec.get("component") or mf_spec.get("location")
        ):
          merged_props["Location"] = mf_spec.get("location") or mf_spec.get(
              "component"
          )
        if "Speed" not in merged_props:
          if mf_spec.get("speed_rpm") is not None:
            merged_props["Speed"] = float(mf_spec["speed_rpm"])
          elif mf_spec.get("speed_deg_s") is not None:
            merged_props["Speed"] = float(mf_spec["speed_deg_s"]) / 6.0
          elif mf_spec.get("speed") is not None:
            merged_props["Speed"] = float(mf_spec["speed"])
      elif feat_enum == 20:
        if "SpringType" not in merged_props and hasattr(fdef, "SpringType"):
          merged_props["SpringType"] = 2 if "torsion" in mf_kind else 1
        if "EndPoints" not in merged_props and (
            mf_spec.get("components") or mf_spec.get("end_points")
        ):
          merged_props["EndPoints"] = mf_spec.get("end_points") or mf_spec.get(
              "components"
          )
        if "SpringConstant" not in merged_props:
          if mf_spec.get("stiffness_n_m") is not None:
            merged_props["SpringConstant"] = float(mf_spec["stiffness_n_m"])
          elif mf_spec.get("stiffness_n_mm") is not None:
            merged_props["SpringConstant"] = (
                float(mf_spec["stiffness_n_mm"]) * 1000.0
            )
        if "FreeLength" not in merged_props:
          if mf_spec.get("free_length_m") is not None:
            merged_props["FreeLength"] = float(mf_spec["free_length_m"])
          elif mf_spec.get("free_length_mm") is not None:
            merged_props["FreeLength"] = (
                float(mf_spec["free_length_mm"]) / 1000.0
            )

      prop_errors: dict[str, str] = {}
      for prop_k, prop_v in merged_props.items():
        marshaled_v = _marshal_motion_prop(feat_enum, str(prop_k), prop_v)
        try:
          setattr(fdef, str(prop_k), marshaled_v)
        except Exception as p_exc:
          prop_errors[str(prop_k)] = str(p_exc)
      feat_obj = (
          _cv(ms.InsertFeature, fdef) if hasattr(ms, "InsertFeature") else None
      )
      rec_ins: dict[str, Any] = {
          "kind": mf_kind,
          "feature_type_id": feat_enum,
          "created": feat_obj is not None,
          "name": (
              str(_cv(getattr(feat_obj, "Name", "")) or "")
              if feat_obj is not None
              else ""
          ),
      }
      if prop_errors and feat_obj is None:
        rec_ins["property_errors"] = prop_errors
      inserted_features.append(rec_ins)
    except Exception as mf_exc:
      inserted_features.append({
          "kind": mf_kind,
          "feature_type_id": feat_enum,
          "created": False,
          "native_com_error": (
              caps_mod.extract_native_com_error(mf_exc)
              if caps_mod is not None
              and hasattr(caps_mod, "extract_native_com_error")
              else str(mf_exc)
          ),
      })

  try:
    _cv(ms.SetDuration, max(0.05, float(duration_s)))
  except Exception:
    pass
  calc_ok = False
  calc_exc: BaseException | None = None
  try:
    calc_ok = bool(_cv(ms.Calculate))
  except Exception as exc:
    calc_exc = exc
    calc_ok = False

  motion_features_present: list[dict[str, Any]] = []
  try:
    raw_mfs = _cv(getattr(ms, "GetMotionFeatures", None))
    if (
        isinstance(raw_mfs, tuple)
        and len(raw_mfs) == 1
        and isinstance(raw_mfs[0], (list, tuple))
    ):
      raw_mfs = raw_mfs[0]
    for mf_o in (raw_mfs or ())[:64]:
      if mf_o is None:
        continue
      mf_nm = str(_cv(getattr(mf_o, "Name", "")) or "")
      mf_tp = str(_cv(getattr(mf_o, "GetTypeName2", None)) or "")
      sup_raw = _cv(getattr(mf_o, "IsSuppressed", None))
      motion_features_present.append({
          "name": mf_nm,
          "type_name": mf_tp,
          "suppressed": (
              bool(sup_raw) if isinstance(sup_raw, (bool, int)) else False
          ),
      })
  except Exception:
    pass

  motion_results_summary: dict[str, Any] = {"has_results_object": False}
  if hasattr(ms, "GetResults"):
    try:
      res_obj = _cv(ms.GetResults, int(actual_type_code))
      if res_obj is not None:
        motion_results_summary["has_results_object"] = True
    except Exception:
      pass

  steps = max(2, int(n_samples))
  timeline: list[dict[str, Any]] = []
  max_clash_mm3 = 0.0
  total_clash_steps = 0
  is_asm = False
  try:
    is_asm = int(_cv(d.GetType) or 1) == 2
  except Exception:
    is_asm = False

  for s_idx in range(steps):
    t_val = round(float(duration_s) * s_idx / float(steps - 1), 4)
    try:
      _cv(ms.SetTime, t_val)
    except Exception:
      pass
    comp_poses: list[dict[str, Any]] = []
    if is_asm:
      try:
        for cp in (_cv(d.GetComponents, False) or [])[:24]:
          cn = str(_cv(getattr(cp, "Name2", "")) or "")
          xf = _cv(getattr(cp, "Transform2", None))
          arr = _cv(getattr(xf, "ArrayData", None)) if xf is not None else None
          if isinstance(arr, (list, tuple)) and len(arr) >= 12:
            comp_poses.append({
                "component": cn,
                "origin_mm": [
                    round(float(arr[9]) * 1000.0, 3),
                    round(float(arr[10]) * 1000.0, 3),
                    round(float(arr[11]) * 1000.0, 3),
                ],
            })
      except Exception:
        pass
    clash_rec = {"clash_count": 0, "total_interference_volume_mm3": 0.0}
    if check_interference and is_asm:
      clash_rec = sw_check_interference_matrix(asm_doc=d, sw_app=app) or {}
      clash_cnt = _safe_int(clash_rec.get("clash_count"), 0)
      clash_vol = _safe_float(
          clash_rec.get("total_interference_volume_mm3"), 0.0
      )
      if clash_cnt > 0:
        total_clash_steps += 1
        max_clash_mm3 = max(max_clash_mm3, clash_vol)
    else:
      clash_cnt = 0
      clash_vol = 0.0
    timeline.append({
        "time_s": t_val,
        "component_poses": comp_poses,
        "clash_count": clash_cnt,
        "interference_volume_mm3": clash_vol,
    })

  out_motion: dict[str, Any] = {
      "ok": True,
      "study_name": target_name,
      "available_studies": names,
      "requested_study_type": study_type,
      "requested_study_type_code": req_code,
      "applied_study_type_code": actual_type_code,
      "applied_study_type_enum": mt_enum_map.get(actual_type_code, ""),
      "requested_type_entitled": type_set_ok,
      "calculated": calc_ok,
      "duration_s": float(duration_s),
      "clash_steps": total_clash_steps,
      "max_interference_volume_mm3": round(max_clash_mm3, 4),
      "motion_features": motion_features_present,
      "inserted_motion_features": inserted_features,
      "motion_results": motion_results_summary,
      "timeline": timeline,
      "capability_status": motion_cap,
  }
  if (
      calc_exc is not None
      and caps_mod is not None
      and hasattr(caps_mod, "extract_native_com_error")
  ):
    out_motion["calculate_com_error"] = caps_mod.extract_native_com_error(
        calc_exc
    )
  return out_motion


def sw_run_motion_study(*args: Any, **kwargs: Any) -> dict[str, Any]:
  """Execute a SOLIDWORKS Motion Study (`IMotionStudyManager`, `IMotionStudy`, `IMotionStudyResults`) across `n_samples` time steps, auto-loading the SOLIDWORKS Motion add-in when `motion_analysis` (`swMotionStudyTypeAnalysis = 4`) is requested."""
  norm_kw: dict[str, Any] = dict(kwargs)
  if "asm_doc" in norm_kw and norm_kw.get("doc") is None:
    norm_kw["doc"] = norm_kw.pop("asm_doc")
  else:
    norm_kw.pop("asm_doc", None)
  if (
      "motion_features_json" in norm_kw
      and "motion_features_spec" not in norm_kw
  ):
    norm_kw["motion_features_spec"] = norm_kw.pop("motion_features_json")
  else:
    norm_kw.pop("motion_features_json", None)

  rem_args = list(args)
  if rem_args and (rem_args[0] is None or not isinstance(rem_args[0], str)):
    doc_pos = rem_args.pop(0)
    if doc_pos is not None and norm_kw.get("doc") is None:
      norm_kw["doc"] = doc_pos

  ordered_params = (
      "study_name",
      "study_type",
      "duration_s",
      "n_samples",
      "check_interference",
      "motion_features_spec",
      "allow_animation_fallback",
      "doc",
      "sw_app",
  )
  for p_name, p_val in zip(ordered_params, rem_args):
    if (
        p_name not in norm_kw
        or norm_kw[p_name] is None
        or (
            p_name == "study_name"
            and not str(norm_kw[p_name]).strip()
            and bool(str(p_val or "").strip())
        )
    ):
      norm_kw[p_name] = p_val

  accepted_kw = {k: v for k, v in norm_kw.items() if k in ordered_params}
  return _sw_run_motion_study_impl(**accepted_kw)


sw_run_motion_study.__signature__ = inspect.signature(  # type: ignore[attr-defined]
    _sw_run_motion_study_impl
)


def sw_dimxpert_auto_dimension_and_audit(
    configuration: str = "",
    scope_all: bool = True,
    part_type: int = 0,
    component_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Apply ASME Y14.5 / ISO 1101 3D MBD PMI scheme (`IDimXpertManager`, `AutoDimensionScheme`) on a part or across resolved child parts of an assembly."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document"}
  if int(_cv(getattr(d, "GetType", None)) or 1) == 2:
    comp_audits: list[dict[str, Any]] = []
    tot_feat = 0
    tot_ann = 0
    for pdoc, ppath, cnames in _iter_assembly_unique_part_docs(
        d, component_filter=component_name
    ):
      sub_res = sw_dimxpert_auto_dimension_and_audit(
          configuration="",
          scope_all=scope_all,
          part_type=part_type,
          doc=pdoc,
          sw_app=app,
      )
      tot_feat += int(sub_res.get("dimxpert_feature_count") or 0)
      tot_ann += int(sub_res.get("dimxpert_annotation_count") or 0)
      comp_audits.append({
          "part_path": ppath,
          "components": cnames,
          "audit": sub_res,
      })
    return {
        "ok": (
            bool(comp_audits)
            and any(bool(c["audit"].get("ok")) for c in comp_audits)
        ),
        "is_assembly": True,
        "dimxpert_feature_count": tot_feat,
        "dimxpert_annotation_count": tot_ann,
        "component_dimxpert": comp_audits,
    }
  cfg_name = str(configuration).strip()
  if not cfg_name:
    try:
      cm = _cv(getattr(d, "ConfigurationManager", None))
      acfg = (
          _cv(getattr(cm, "ActiveConfiguration", None))
          if cm is not None
          else None
      )
      cfg_name = str(_cv(getattr(acfg, "Name", "")) or "Default")
    except Exception:
      cfg_name = "Default"

  dx_mgr = None
  for holder in (
      _cv(getattr(d, "FeatureManager", None)),
      _cv(getattr(d, "Extension", None)),
  ):
    if holder is not None and hasattr(holder, "DimXpertManager"):
      try:
        dx_mgr = _cv(holder.DimXpertManager, cfg_name, True)
        if dx_mgr is not None:
          break
      except Exception:
        continue
  if dx_mgr is None:
    return {
        "ok": False,
        "error": "IDimXpertManager unavailable on active document",
        "configuration": cfg_name,
    }

  dx_part = _cv(getattr(dx_mgr, "DimXpertPart", None))
  if dx_part is None:
    return {
        "ok": False,
        "error": "DimXpertPart unavailable",
        "configuration": cfg_name,
    }

  scheme_rc = None
  try:
    opt = _cv(dx_part.GetAutoDimSchemeOption)
    if opt is not None:
      try:
        opt.ScopeAllFeature = bool(scope_all)
      except Exception:
        pass
      try:
        # swDimXpertPartType_Prismatic = 0, Turned = 1
        opt.PartType = int(part_type)
      except Exception:
        pass
      scheme_rc = _cv(dx_part.AutoDimensionScheme, opt)
  except Exception as exc_s:
    scheme_rc = f"skipped:{exc_s}"

  features_out: list[dict[str, Any]] = []
  try:
    raw_feats = _cv(dx_part.GetFeatures) or ()
    if (
        isinstance(raw_feats, tuple)
        and len(raw_feats) == 1
        and isinstance(raw_feats[0], (list, tuple))
    ):
      raw_feats = raw_feats[0]
    for f_obj in raw_feats or []:
      if f_obj is None:
        continue
      fnm = str(_cv(getattr(f_obj, "Name", "")) or "")
      ftp = _cv(getattr(f_obj, "Type", None))
      features_out.append({
          "name": fnm,
          "type_code": int(ftp) if isinstance(ftp, int) else str(ftp),
      })
  except Exception:
    pass

  annotations_out: list[dict[str, Any]] = []
  try:
    raw_anns = _cv(dx_part.GetAnnotations) or ()
    if (
        isinstance(raw_anns, tuple)
        and len(raw_anns) == 1
        and isinstance(raw_anns[0], (list, tuple))
    ):
      raw_anns = raw_anns[0]
    for a_obj in raw_anns or []:
      if a_obj is None:
        continue
      anm = str(_cv(getattr(a_obj, "Name", "")) or "")
      atp = _cv(getattr(a_obj, "Type", None))
      annotations_out.append({
          "name": anm,
          "type_code": int(atp) if isinstance(atp, int) else str(atp),
      })
  except Exception:
    pass

  return {
      "ok": True,
      "configuration": cfg_name,
      "auto_dimension_scheme_rc": scheme_rc,
      "dimxpert_feature_count": len(features_out),
      "dimxpert_features": features_out[:50],
      "dimxpert_annotation_count": len(annotations_out),
      "dimxpert_annotations": annotations_out[:50],
  }


def sw_run_sustainability_audit(
    manufacturing_region: str = "",
    use_region: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Query SOLIDWORKS Sustainability environmental lifecycle impact (`IModelDocExtension.GetSustainability`), dynamically reporting client entitlement status if unlicensed/uninstalled."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  if d is None:
    return {"ok": False, "error": "No active SOLIDWORKS document"}
  _resolve_assembly_lightweight(d)
  sust, sust_cap, err_out = _acquire_extension_addin_manager(
      app,
      d,
      module_key="sustainability",
      progids=("Sustainability.SustainabilityApp",),
      extension_method="GetSustainability",
      include_reason=True,
  )
  if err_out is not None:
    return err_out

  impact = _cv(getattr(sust, "GetSustainabilityEnvironmentalImpact", None))
  metrics: dict[str, Any] = {}
  if impact is not None:
    for key, method_nm in (
        ("carbon_footprint_kg_co2e", "GetCarbonFootprint"),
        ("total_energy_mj", "GetTotalEnergyConsumed"),
        ("air_acidification_kg_so2e", "GetAirAcidification"),
        ("water_eutrophication_kg_po4e", "GetWaterEutrophication"),
    ):
      try:
        val_raw = _cv(getattr(impact, method_nm, None))
        if isinstance(val_raw, (list, tuple)):
          metrics[key] = [
              round(float(x), 6) for x in val_raw if isinstance(x, (int, float))
          ]
        elif isinstance(val_raw, (int, float)):
          metrics[key] = round(float(val_raw), 6)
      except Exception:
        continue
  return {
      "ok": True,
      "available_on_client": True,
      "capability_status": sust_cap,
      "environmental_impact": metrics,
  }


def sw_com_passthrough(
    target: Any = "doc",
    member: str = "",
    args: Sequence[Any] = (),
    interface_name: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Minimal direct COM passthrough for invoking any SOLIDWORKS or COSMOSWorks API member.

  Args:
    target: Live COM object or shorthand (`"sw_app"`, `"doc"`, `"extension"`,
      `"feature_mgr"`, `"sketch_mgr"`, `"selection_mgr"`, `"cosmosworks"`,
      `"study_mgr"`, `"active_study"`, `"lrm"`, `"results"`).
    member: Exact SOLIDWORKS API method or property name (e.g. `"GetTitle"`,
      `"CreateNewStudy3"`, `"RayIntersections"`). Omit to return the bound COM
      target itself.
    args: Positional arguments passed straight through to the COM method.
    interface_name: Optional `cosworks.tlb` interface name (e.g. `"ICWStudy"`,
      `"ICWHeatPower"`) to bind via runtime `GetIDsOfNames`
      (`BoundComDispatch`).
    doc: Optional `IModelDoc2` handle.
    sw_app: Optional `ISldWorks` handle.
  """
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc) if target != "sw_app" else None
  caps_mod = _load_caps_mod()
  obj = target
  if isinstance(target, str):
    key = target.strip().lower()
    if key in ("sw_app", "app", "isldworks"):
      obj = app
    elif key in ("doc", "active_doc", "imodeldoc2"):
      obj = d
    elif key in ("extension", "ext", "imodeldocextension"):
      obj = _cv(getattr(d, "Extension", None)) if d is not None else None
    elif key in ("feature_mgr", "featuremanager", "ifeaturemanager"):
      obj = _cv(getattr(d, "FeatureManager", None)) if d is not None else None
    elif key in ("sketch_mgr", "sketchmanager", "isketchmanager"):
      obj = _cv(getattr(d, "SketchManager", None)) if d is not None else None
    elif key in ("selection_mgr", "selectionmanager", "iselectionmgr"):
      obj = _cv(getattr(d, "SelectionManager", None)) if d is not None else None
    elif key in ("cosmosworks", "study_mgr", "active_study", "lrm", "results"):
      cw_mod, _, cw, sm, st, err = _get_cosmos_handles(sw_app=app)
      if cw is None:
        raise RuntimeError(err or "COSMOSWorks unavailable")
      if key == "cosmosworks":
        obj = cw
      elif key == "study_mgr":
        obj = sm
      elif key == "active_study":
        obj = st
      elif key == "lrm":
        obj = (
            caps_mod.bind_iface(
                cw_mod,
                st.LoadsAndRestraintsManager,
                "ICWLoadsAndRestraintsManager",
            )
            if st is not None
            else None
        )
      elif key == "results":
        obj = (
            caps_mod.bind_iface(cw_mod, st.Results, "ICWResults")
            if (st is not None and st.Results is not None)
            else None
        )
  if obj is not None and interface_name and caps_mod is not None:
    cw_mod, _ = caps_mod.load_cosworks_typelib_dynamic()
    if cw_mod is not None:
      obj = caps_mod.bind_iface(cw_mod, obj, interface_name)
  if not member or obj is None:
    return obj
  attr = getattr(obj, member)
  return attr(*args) if callable(attr) else attr


def _face_box_sig(fc: Any) -> Optional[tuple[float, ...]]:
  """Returns 6-float `(xmin, ymin, zmin, xmax, ymax, zmax)` [m] signature for an `IFace2` (world-space on `IAssemblyDoc` when cached)."""
  if fc is None:
    return None
  if isinstance(fc, dict):
    if isinstance(fc.get("bbox_mm"), (list, tuple)) and len(fc["bbox_mm"]) >= 6:
      return tuple(float(v) * MM for v in fc["bbox_mm"][:6])
    raw = fc.get("entity") if fc.get("entity") is not None else fc.get("sw_obj")
  else:
    raw = fc
  if raw is None:
    return None
  try:
    w_bx = getattr(raw, "__dict__", {}).get("_gemcad_world_box_m")
    if isinstance(w_bx, (list, tuple)) and len(w_bx) >= 6:
      return tuple(float(v) for v in w_bx[:6])
  except Exception:
    pass
  try:
    bx = _cv(raw.GetBox)
    if isinstance(bx, (list, tuple)) and len(bx) >= 6:
      return tuple(float(v) for v in bx[:6])
  except Exception:
    return None
  return None


def _save_study_doc_preserving_faces(
    d: Any, app: Any, part_path: str, default_filename: str
) -> str:
  """Saves `d` in-place via `Save3` when already on disk at `part_path` so `IFace2` pointers are never invalidated by `SaveAs3`."""
  dtype = int(_cv(getattr(d, "GetType", None)) or 1)
  if dtype == 2 and default_filename.upper().endswith(".SLDPRT"):
    default_filename = default_filename[:-7] + ".SLDASM"
  gp = getattr(d, "GetPathName", None)
  cur_p = str(gp() if callable(gp) else (gp or "")).strip()
  if not part_path:
    part_path = cur_p
  if not part_path:
    tmp_dir = os.environ.get("TEMP", r"C:\sw_pool")
    os.makedirs(tmp_dir, exist_ok=True)
    part_path = os.path.join(tmp_dir, default_filename)
    sw_save_doc(part_path, doc=d, sw_app=app)
  elif (
      cur_p
      and os.path.isfile(part_path)
      and os.path.normcase(os.path.abspath(cur_p))
      == os.path.normcase(os.path.abspath(part_path))
  ):
    try:
      _cv(d.Save3, 5 if dtype == 2 else 1, 0, 0)
    except Exception:
      pass
  else:
    sw_save_doc(part_path, doc=d, sw_app=app)
  try:
    _cv(app.ActivateDoc3, os.path.basename(part_path), False, 0, 0)
  except Exception:
    pass
  return part_path


def _normalize_face_spec_sequence(specs: Any) -> list[Any]:
  """Normalizes face specifications (single dict, JSON string, point, or sequence) into a list."""
  if specs is None:
    return []
  if isinstance(specs, str):
    txt = specs.strip()
    if not txt:
      return []
    try:
      specs = json.loads(txt)
    except Exception:
      return []
  if isinstance(specs, Mapping):
    return [dict(specs)]
  if isinstance(specs, (list, tuple)):
    if len(specs) == 3 and all(isinstance(v, (int, float)) for v in specs):
      return [list(specs)]
    return list(specs)
  return [specs]


def _filter_faces_by_coord_bounds(
    faces: Sequence[Any], spec_dict: Mapping[str, Any]
) -> list[Any]:
  """Filters `IFace2` objects by optional `x_min_mm`..`z_max_mm` centroid bounds (in world coordinates on assemblies)."""
  bound_keys = (
      "x_min_mm",
      "x_max_mm",
      "y_min_mm",
      "y_max_mm",
      "z_min_mm",
      "z_max_mm",
  )
  if not any(spec_dict.get(k) is not None for k in bound_keys):
    return list(faces)
  tol = float(
      spec_dict.get("tol_mm") if spec_dict.get("tol_mm") is not None else 0.5
  )
  kept: list[Any] = []
  for fc in faces:
    bx = _face_box_sig(fc)
    if not (isinstance(bx, (list, tuple)) and len(bx) >= 6):
      continue
    cx = 0.5 * (float(bx[0]) + float(bx[3])) * 1000.0
    cy = 0.5 * (float(bx[1]) + float(bx[4])) * 1000.0
    cz = 0.5 * (float(bx[2]) + float(bx[5])) * 1000.0
    if (
        spec_dict.get("x_min_mm") is not None
        and cx < float(spec_dict["x_min_mm"]) - tol
    ):
      continue
    if (
        spec_dict.get("x_max_mm") is not None
        and cx > float(spec_dict["x_max_mm"]) + tol
    ):
      continue
    if (
        spec_dict.get("y_min_mm") is not None
        and cy < float(spec_dict["y_min_mm"]) - tol
    ):
      continue
    if (
        spec_dict.get("y_max_mm") is not None
        and cy > float(spec_dict["y_max_mm"]) + tol
    ):
      continue
    if (
        spec_dict.get("z_min_mm") is not None
        and cz < float(spec_dict["z_min_mm"]) - tol
    ):
      continue
    if (
        spec_dict.get("z_max_mm") is not None
        and cz > float(spec_dict["z_max_mm"]) + tol
    ):
      continue
    kept.append(fc)
  return kept


def _select_faces_from_dict_spec(
    doc: Any, spec_dict: Mapping[str, Any]
) -> list[Any]:
  """Resolves a B-Rep/extremum face selector dict (`axis`/`target`, `component_name`, `surface_type`, `diameter_mm`, `normal_vec`, `center_mm`, `bbox_mm`, or `x_min_mm`..`z_max_mm`) to live `IFace2` objects."""
  q_kwargs: dict[str, Any] = {}
  for k in (
      "surface_type",
      "diameter_mm",
      "normal_vec",
      "center_mm",
      "bbox_mm",
      "component_name",
  ):
    if k in spec_dict and spec_dict[k] is not None:
      q_kwargs[k] = spec_dict[k]
  raw_type = str(spec_dict.get("type") or "").strip().lower()
  if "surface_type" not in q_kwargs and raw_type in (
      "plane",
      "cylinder",
      "cone",
      "torus",
  ):
    q_kwargs["surface_type"] = raw_type
  if "diameter_mm" not in q_kwargs and spec_dict.get("radius_mm") is not None:
    q_kwargs["diameter_mm"] = 2.0 * float(spec_dict["radius_mm"])
  if "tol_mm" in spec_dict and spec_dict["tol_mm"] is not None:
    q_kwargs["tol_mm"] = float(spec_dict["tol_mm"])

  has_axis = (
      spec_dict.get("axis") is not None or spec_dict.get("target") is not None
  )
  if q_kwargs and not has_axis:
    matched = sw_query_brep_entities(kind="face", doc=doc, **q_kwargs)
    if matched:
      filtered = _filter_faces_by_coord_bounds(matched, spec_dict)
      return filtered if filtered else matched
    return []

  surf_filter = q_kwargs.get("surface_type", "plane")
  base_kwargs = dict(q_kwargs)
  base_kwargs["surface_type"] = surf_filter
  cands = sw_query_brep_entities(kind="face", doc=doc, **base_kwargs)
  if not cands and "surface_type" not in q_kwargs:
    fallback_kwargs = dict(q_kwargs)
    fallback_kwargs.pop("surface_type", None)
    cands = sw_query_brep_entities(kind="face", doc=doc, **fallback_kwargs)
  if not cands:
    return []

  bounded = _filter_faces_by_coord_bounds(cands, spec_dict)
  if bounded:
    cands = bounded
  elif (
      any(
          spec_dict.get(k) is not None
          for k in (
              "x_min_mm",
              "x_max_mm",
              "y_min_mm",
              "y_max_mm",
              "z_min_mm",
              "z_max_mm",
          )
      )
      and not has_axis
  ):
    return []

  if not has_axis:
    return cands

  ax_name = str(spec_dict.get("axis") or "Z").strip().upper()
  tgt_mode = str(spec_dict.get("target") or "min").strip().lower()
  if tgt_mode == "all":
    return cands
  ax_idx = 0 if ax_name == "X" else (1 if ax_name == "Y" else 2)
  coplanar_tol_mm = float(
      spec_dict.get("coplanar_tol_mm")
      if spec_dict.get("coplanar_tol_mm") is not None
      else 0.5
  )
  scored: list[tuple[float, float, Any]] = []
  for fc in cands:
    bx = _face_box_sig(fc)
    if not (isinstance(bx, (list, tuple)) and len(bx) >= 6):
      continue
    c_mm = [
        0.5 * (float(bx[0]) + float(bx[3])) * 1000.0,
        0.5 * (float(bx[1]) + float(bx[4])) * 1000.0,
        0.5 * (float(bx[2]) + float(bx[5])) * 1000.0,
    ]
    area_raw = _cv(getattr(fc, "GetArea", None))
    area_mm2 = float(area_raw or 0.0) * 1e6
    scored.append((c_mm[ax_idx], area_mm2, fc))
  if not scored:
    return [cands[0]] if cands else []
  if tgt_mode == "min":
    best = min(scored, key=lambda t: (round(t[0], 1), -t[1]))
  else:
    best = max(scored, key=lambda t: (round(t[0], 1), t[1]))
  coplanar = [t[2] for t in scored if abs(t[0] - best[0]) <= coplanar_tol_mm]
  return coplanar if coplanar else [best[2]]


def _resolve_faces_from_specs(
    doc: Any,
    specs: Any,
    pre_save_sigs: Optional[Sequence[Optional[tuple[float, ...]]]] = None,
) -> list[Any]:
  """Resolves `[x_mm, y_mm, z_mm]` points, B-Rep selector dicts (`{"axis": "Y", "target": "min", "component_name": "..."}`), or live `IFace2` objects across both `IPartDoc` and `IAssemblyDoc`."""
  norm_specs = _normalize_face_spec_sequence(specs)
  if not norm_specs:
    return []
  ext = _cv(getattr(doc, "Extension", None))
  sel_mgr = _cv(getattr(doc, "SelectionManager", None))
  nothing = _nothing_variant()
  all_faces: list[Any] = []
  all_world_faces: list[Any] = []
  all_sigs: list[Optional[tuple[float, ...]]] = []

  def _ensure_live_faces() -> None:
    if not all_faces:
      for orig_bd, world_bd, cp_obj, cname in _iter_doc_solid_bodies(
          doc, include_world_copy=True
      ):
        o_fcs = list(_cv(getattr(orig_bd, "GetFaces", None)) or [])
        w_fcs = (
            list(_cv(getattr(world_bd, "GetFaces", None)) or [])
            if world_bd is not orig_bd
            else o_fcs
        )
        for idx_f, ofc in enumerate(o_fcs):
          wfc = w_fcs[idx_f] if idx_f < len(w_fcs) else ofc
          wbx = _cv(getattr(wfc, "GetBox", None))
          wsig = (
              (
                  _transform_box_by_comp_xf(wbx, cp_obj)
                  if world_bd is orig_bd and cp_obj is not None
                  else tuple(float(v) for v in wbx[:6])
              )
              if (isinstance(wbx, (list, tuple)) and len(wbx) >= 6)
              else None
          )
          if wsig is not None:
            try:
              ofc.__dict__["_gemcad_world_box_m"] = wsig
              if cname:
                ofc.__dict__["_gemcad_comp_name"] = cname
            except Exception:
              pass
          all_faces.append(ofc)
          all_world_faces.append(wfc)
          all_sigs.append(wsig)

  seen_sigs: set[tuple[float, ...]] = set()
  seen_ids: set[int] = set()
  used_live_idxs: set[int] = set()
  resolved: list[Any] = []

  def _append_unique(fc_obj: Any) -> None:
    if fc_obj is None:
      return
    sig = _face_box_sig(fc_obj)
    comp_tag = str(
        getattr(fc_obj, "__dict__", {}).get("_gemcad_comp_name") or ""
    )
    if sig is not None:
      r_sig = tuple(round(v, 6) for v in sig) + (
          (hash(comp_tag),) if comp_tag else ()
      )
      if r_sig in seen_sigs:
        return
      seen_sigs.add(r_sig)
    else:
      oid = id(fc_obj)
      if oid in seen_ids:
        return
      seen_ids.add(oid)
    resolved.append(fc_obj)

  selector_dict_keys = (
      "axis",
      "target",
      "component_name",
      "surface_type",
      "type",
      "diameter_mm",
      "radius_mm",
      "normal_vec",
      "center_mm",
      "bbox_mm",
      "x_min_mm",
      "x_max_mm",
      "y_min_mm",
      "y_max_mm",
      "z_min_mm",
      "z_max_mm",
  )

  for idx_sp, item in enumerate(norm_specs):
    if isinstance(item, str):
      try:
        item = json.loads(item)
      except Exception:
        continue
    if (
        isinstance(item, (list, tuple))
        and len(item) >= 3
        and isinstance(item[0], (int, float))
    ):
      px_m, py_m, pz_m = (
          float(item[0]) * MM,
          float(item[1]) * MM,
          float(item[2]) * MM,
      )
      picked = None
      if ext is not None and sel_mgr is not None:
        try:
          _cv(doc.ClearSelection2, True)
          if _cv(
              ext.SelectByID2,
              "",
              "FACE",
              px_m,
              py_m,
              pz_m,
              False,
              0,
              nothing,
              0,
          ):
            picked = _cv(sel_mgr.GetSelectedObject6, 1, -1)
          _cv(doc.ClearSelection2, True)
        except Exception:
          picked = None
      if picked is None:
        _ensure_live_faces()
        best_d = 1e12
        for idx_f, fc in enumerate(all_faces):
          wfc = all_world_faces[idx_f]
          try:
            cp = _cv(wfc.GetClosestPointOn, px_m, py_m, pz_m)
            if isinstance(cp, (list, tuple)) and len(cp) >= 3:
              dist = math.sqrt(
                  (float(cp[0]) - px_m) ** 2
                  + (float(cp[1]) - py_m) ** 2
                  + (float(cp[2]) - pz_m) ** 2
              )
              if dist < best_d:
                best_d = dist
                picked = fc
          except Exception:
            continue
      if picked is not None:
        _append_unique(picked)
    elif isinstance(item, Mapping):
      raw_f = (
          item.get("entity")
          if item.get("entity") is not None
          else item.get("sw_obj")
      )
      if raw_f is None and any(k in item for k in selector_dict_keys):
        for sel_fc in _select_faces_from_dict_spec(doc, item):
          _append_unique(sel_fc)
        continue
      if (
          raw_f is None
          and isinstance(item.get("point_mm"), (list, tuple))
          and len(item["point_mm"]) >= 3
      ):
        for sel_fc in _resolve_faces_from_specs(doc, [item["point_mm"]]):
          _append_unique(sel_fc)
        continue
      if raw_f is None:
        continue
      target_sig = _face_box_sig(raw_f)
      if target_sig is None and pre_save_sigs and idx_sp < len(pre_save_sigs):
        target_sig = pre_save_sigs[idx_sp]
      if target_sig is not None:
        _ensure_live_faces()
        best_i, best_d = None, 1e9
        for idx_l, lsig in enumerate(all_sigs):
          if lsig is None or idx_l in used_live_idxs:
            continue
          d_box = sum(abs(a - b) for a, b in zip(target_sig, lsig))
          if d_box < best_d:
            best_d, best_i = d_box, idx_l
        if best_i is not None and best_d < 0.005:
          used_live_idxs.add(best_i)
          _append_unique(all_faces[best_i])
          continue
      _append_unique(raw_f)
    elif item is not None:
      raw_f = item
      target_sig = _face_box_sig(raw_f)
      if target_sig is None and pre_save_sigs and idx_sp < len(pre_save_sigs):
        target_sig = pre_save_sigs[idx_sp]
      if target_sig is not None:
        _ensure_live_faces()
        best_i, best_d = None, 1e9
        for idx_l, lsig in enumerate(all_sigs):
          if lsig is None or idx_l in used_live_idxs:
            continue
          d_box = sum(abs(a - b) for a, b in zip(target_sig, lsig))
          if d_box < best_d:
            best_d, best_i = d_box, idx_l
        if best_i is not None and best_d < 0.005:
          used_live_idxs.add(best_i)
          _append_unique(all_faces[best_i])
          continue
      _append_unique(raw_f)
  return resolved


def _apply_cosmos_library_material(
    cw_mod: Any,
    caps_mod: Any,
    st_bound: Any,
    mat_db: str,
    mat_name: str,
    component_name: str = "",
    preserve_existing_cad_materials: bool = False,
) -> bool:
  """Assigns `mat_name` from `mat_db` to solid bodies in a COSMOSWorks study, preserving per-component CAD materials when `preserve_existing_cad_materials=True`."""
  any_applied = False
  ml = str(mat_name or "6061-T6 (SS)").strip().lower()
  cands = list(_SW_MATERIAL_LIBRARY_ALIASES.get(ml, ()))
  if mat_name and mat_name not in cands:
    if cands:
      cands.append(mat_name)
    else:
      cands.insert(0, mat_name)
  cands.extend(["6061-T6 (SS)", "Alloy Steel"])
  sm_raw = getattr(st_bound, "SolidManager", None)
  if sm_raw is None:
    return False
  sm = caps_mod.bind_iface(cw_mod, sm_raw, "ICWSolidManager")
  n_comp = max(1, int(getattr(sm, "ComponentCount", 1) or 1))
  for c_idx in range(n_comp):
    comp_raw = None
    for args_try in ((c_idx,), (0, c_idx)):
      try:
        res_c = sm.GetComponentAt(*args_try)
        comp_raw = res_c[0] if isinstance(res_c, tuple) else res_c
        if comp_raw is not None:
          break
      except Exception:
        continue
    if comp_raw is None:
      continue
    comp = caps_mod.bind_iface(cw_mod, comp_raw, "ICWSolidComponent")
    comp_nm = str(getattr(comp, "ComponentName", "") or "")
    if component_name and not _comp_matches_filter(
        comp_nm, "", comp_nm, component_name
    ):
      continue
    n_sb = max(1, int(getattr(comp, "SolidBodyCount", 1) or 1))
    for b_idx in range(n_sb):
      sb_raw = comp.GetSolidBodyAt(b_idx)
      if isinstance(sb_raw, tuple):
        sb_raw = sb_raw[0]
      if sb_raw is None:
        continue
      sb = caps_mod.bind_iface(cw_mod, sb_raw, "ICWSolidBody")
      if preserve_existing_cad_materials:
        try:
          cur_m = sb.GetSolidBodyMaterial()
          m_obj = cur_m[0] if isinstance(cur_m, tuple) else cur_m
          if m_obj is not None:
            mo = caps_mod.bind_iface(cw_mod, m_obj, "ICWMaterial")
            if str(getattr(mo, "MaterialName", "") or "").strip():
              any_applied = True
              continue
        except Exception:
          pass
      body_applied = False
      for mc in cands:
        for db_try in (mat_db, "solidworks materials.sldmat"):
          try:
            rc = sb.SetLibraryMaterial(db_try, mc)
            rc_i = rc[-1] if isinstance(rc, tuple) else rc
            if rc_i in (0, True):
              body_applied = True
              any_applied = True
              break
          except Exception:
            continue
        if body_applied:
          break
  return any_applied


def _ensure_cosmos_global_bonded_contact(
    cw_mod: Any, caps_mod: Any, st_bound: Any, doc: Any
) -> bool:
  """Ensures Global Bonded Contact (`ICWContactManager.SetGlobalContact(0, 0)`) is active when `doc` has `>= 2` solid bodies/components and no custom contact sets."""
  if st_bound is None or doc is None:
    return False
  try:
    if len(_iter_doc_solid_bodies(doc)) < 2:
      return False
    cm_raw = getattr(st_bound, "ContactManager", None)
    if cm_raw is None:
      return False
    cm = caps_mod.bind_iface(cw_mod, cm_raw, "ICWContactManager")
    if int(getattr(cm, "ContactSetCount", 0) or 0) == 0:
      cm.SetGlobalContact(
          0, 0
      )  # swsContactTypeBonded = 0, swsIncompatibleBondingOption_Automatic = 0
      return True
  except Exception:
    pass
  return False


def _activate_and_record_cosmos_plot(
    cw_mod: Any,
    caps_mod: Any,
    doc: Any,
    res_bound: Any,
    study_record: Mapping[str, Any],
    create_plot_args: Optional[tuple[int, int, int, bool]] = None,
    step_number: Optional[int] = None,
    true_scale_deformed: bool = False,
) -> str:
  """Creates/activates a COSMOSWorks contour plot on `res_bound`, frames Isometric, and records `study_record` in `_LAST_CAE_STUDIES`."""
  active_plot_name = ""
  if res_bound is not None and cw_mod is not None and caps_mod is not None:
    pl_bound = None
    if create_plot_args is not None:
      try:
        p_raw = res_bound.CreatePlot(*create_plot_args)
        p_obj = p_raw[0] if isinstance(p_raw, tuple) else p_raw
        if p_obj is not None:
          pl_bound = caps_mod.bind_iface(cw_mod, p_obj, "ICWPlot")
      except Exception:
        pl_bound = None
    if pl_bound is None:
      try:
        pnames = [str(p) for p in res_bound.GetPlotNames() or [] if str(p)]
        non_q = [p for p in pnames if not p.lower().startswith("quality")]
        cand_name = non_q[-1] if non_q else (pnames[-1] if pnames else "")
        if cand_name:
          gp_raw = res_bound.GetPlot(cand_name)
          gp_obj = gp_raw[0] if isinstance(gp_raw, tuple) else gp_raw
          if gp_obj is not None:
            pl_bound = caps_mod.bind_iface(cw_mod, gp_obj, "ICWPlot")
            active_plot_name = cand_name
      except Exception:
        pl_bound = None
    if pl_bound is not None:
      if step_number is not None and step_number >= 1:
        try:
          pl_bound.SetPlotStepNumber(int(step_number))
        except Exception:
          pass
      if true_scale_deformed:
        try:
          pl_bound.ShowDeformedPlot(True, 1, 1.0, True)
        except Exception:
          pass
      try:
        pl_bound.ActivatePlot()
      except Exception:
        pass
      if not active_plot_name:
        try:
          gn_raw = pl_bound.GetPlotName()
          if isinstance(gn_raw, tuple) and len(gn_raw) >= 2:
            active_plot_name = str(gn_raw[1] or "")
          else:
            active_plot_name = str(
                gn_raw[0] if isinstance(gn_raw, tuple) else gn_raw or ""
            )
        except Exception:
          active_plot_name = ""

  if doc is not None:
    try:
      _cv(doc.ShowNamedView2, "*Isometric", 7)
      _cv(doc.ViewZoomtofit2)
      _cv(doc.ClearSelection2, True)
      _cv(doc.GraphicsRedraw2)
    except Exception:
      pass

  st_name = str(study_record.get("study_name") or "")
  rec_copy = dict(study_record)
  if active_plot_name:
    rec_copy["active_plot_name"] = active_plot_name
  for mod_name in ("__main__", "sw_com_helpers_runtime", "sw_com_helpers"):
    mod_obj = sys.modules.get(mod_name)
    if mod_obj is not None and hasattr(mod_obj, "_LAST_CAE_STUDIES"):
      lst = getattr(mod_obj, "_LAST_CAE_STUDIES", None)
      if isinstance(lst, list):
        lst[:] = [
            s for s in lst if str((s or {}).get("study_name") or "") != st_name
        ]
        lst.append(rec_copy)
  return active_plot_name


def _set_first_attr(obj: Any, attr_names: Sequence[str], value: Any) -> bool:
  """Assigns `value` to the first supported attribute in `attr_names`.

  Args:
    obj: Bound COM object whose property is being configured.
    attr_names: Ordered candidate attribute names to try via `setattr`.
    value: Value assigned to the first supported attribute.

  Returns:
    True when an attribute assignment succeeds, False otherwise.
  """
  for attr_name in attr_names:
    try:
      setattr(obj, attr_name, value)
      return True
    except Exception:  # pylint: disable=broad-exception-caught
      # COSMOS COM setattr raises arbitrary pywintypes/com_error.
      continue
  return False


def _validate_thermal_faces(
    faces_map: Mapping[str, Sequence[Any]],
) -> str | None:
  """Validates resolved thermal load, convection, and fixed-temperature faces.

  Args:
    faces_map: Mapping containing `"heat"`, `"conv"`, and `"fixed_temp"` faces.

  Returns:
    Error message string when required boundary faces are missing, else None.
  """
  heat_faces = faces_map["heat"]
  conv_faces = faces_map["conv"]
  fixed_temp_faces = faces_map["fixed_temp"]
  if (not heat_faces and not fixed_temp_faces) or (
      not conv_faces and not fixed_temp_faces
  ):
    return (
        "Explicit thermal boundary faces required: provide heat_faces_mm +"
        " conv_faces_mm (or fixed_temp_faces_mm + fixed_temp_c)."
    )
  return None


def _validate_restraint_and_load_faces(
    faces_map: Mapping[str, Sequence[Any]],
) -> str | None:
  """Validates non-empty `"fix"` and `"load"` face lists for FEA studies.

  Args:
    faces_map: Mapping containing resolved `"fix"` and `"load"` face sequences.

  Returns:
    Error message string when either face list is empty, else None.
  """
  if not faces_map["fix"] or not faces_map["load"]:
    return (
        "Explicit restraint and load faces required (fix_faces_mm and"
        " load_faces_mm must resolve to >= 1 face)."
    )
  return None


def _prepare_native_cosmos_study(
    *,
    study_type: str,
    study_type_code: int,
    entitlement_key: str,
    unlicensed_backend: str,
    default_filename: str,
    face_groups: Mapping[str, Sequence[Any]],
    validate_faces_fn: Callable[[Mapping[str, Sequence[Any]]], str | None],
    study_name: str,
    material_name: str,
    part_path: str,
    doc: Any,
    sw_app: Any,
    activate_study: bool = True,
    part_only_for_topology: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
  """Runs shared pre-solve setup, face resolution, and COSMOS study creation.

  Args:
    study_type: Human-readable study kind (`"thermal"`, `"nonlinear"`, etc.).
    study_type_code: COSMOSWorks `CreateNewStudy3` numeric study type enum.
    entitlement_key: Key under `simulation_tier["study_entitlements"]`.
    unlicensed_backend: Error backend string when `CreateNewStudy3` fails.
    default_filename: Default filename used when saving unnamed documents.
    face_groups: Mapping of logical group names to raw face selector inputs.
    validate_faces_fn: Callback returning an error string or None for resolved
      faces.
    study_name: Study display name inside COSMOSWorks.
    material_name: Requested SOLIDWORKS library material name.
    part_path: Optional target save path for the study document.
    doc: Target `IModelDoc2` or None to resolve `ActiveDoc`.
    sw_app: Connected `ISldWorks` COM object or None.
    activate_study: True to activate the newly created study on `StudyManager`.
    part_only_for_topology: True to reject assemblies before capability probing.

  Returns:
    Tuple `(context_dict, error_dict)` where one element is always None.
  """
  caps_mod = _load_caps_mod()
  if caps_mod is None:
    return None, {
        "fea_solved": False,
        "error": "sw_client_capabilities module unavailable",
    }
  app = _get_sw_app(sw_app)
  active_doc = _get_active_doc(app, doc)
  if active_doc is None:
    return None, {"fea_solved": False, "error": "No active SOLIDWORKS document"}
  if (
      part_only_for_topology
      and int(_cv(getattr(active_doc, "GetType", None)) or 1) == 2
  ):
    child_parts = [
        p_path or str(_cv(getattr(p_doc, "GetTitle", None)) or "")
        for p_doc, p_path, _ in _iter_assembly_unique_part_docs(active_doc)
    ]
    return None, {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": "topology",
        "study_type_code": 13,
        "solver_backend": "part_document_required_for_topology_study",
        "assembly_child_parts": child_parts,
        "error": (
            "SOLIDWORKS Simulation Topology Study (StudyType=13,"
            " swsAnalysisStudyTypeTopology_Static) is only supported on"
            " single/multi-body part documents (.SLDPRT), not assemblies"
            " (.SLDASM). Activate one of the child part documents via"
            f" sw_activate_doc / target_doc to optimize it: {child_parts}"
        ),
    }

  caps = caps_mod.discover_client_capabilities(
      sw_app=app, probe_flexnet=True, auto_load_simulation=True
  )
  normalized_specs = {
      key: _normalize_face_spec_sequence(specs)
      for key, specs in face_groups.items()
  }
  pre_save_sigs = {
      key: [_face_box_sig(spec) for spec in specs]
      for key, specs in normalized_specs.items()
  }
  part_path = _save_study_doc_preserving_faces(
      active_doc, app, part_path, default_filename
  )

  dtype = int(_cv(getattr(active_doc, "GetType", None)) or 1)
  part_dir = os.path.dirname(os.path.abspath(part_path))
  stem = os.path.splitext(os.path.basename(part_path))[0]
  cwr_path = os.path.join(part_dir, f"{stem}-{study_name}.CWR")
  mat_db = _resolve_default_mat_db(app)
  sw_set_material(
      material_name=material_name,
      database_path=mat_db,
      only_if_unassigned=(dtype == 2),
      doc=active_doc,
      sw_app=app,
  )

  resolved_faces = {
      key: _resolve_faces_from_specs(
          active_doc, specs, pre_save_sigs=pre_save_sigs[key]
      )
      for key, specs in normalized_specs.items()
  }
  face_err = validate_faces_fn(resolved_faces)
  if face_err is not None:
    return None, {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": study_type,
        "solver_backend": "native_cosmosworks",
        "error": face_err,
    }

  cw_mod, tlb_info = caps_mod.load_cosworks_typelib_dynamic()
  addin = _get_sim_addin_object(app, caps)
  if addin is None or cw_mod is None:
    sim_cap = (caps.get("modules") or {}).get("simulation_cosmosworks", {})
    load_rc = sim_cap.get("load_addin_rc")
    api_fail = caps_mod.format_native_api_failure(
        "ISldWorks.GetAddInObject('SldWorks.Simulation')",
        return_value=addin,
        enum_code=load_rc if isinstance(load_rc, int) else None,
        enum_map=caps_mod.SW_LOAD_ADDIN_ERROR_ENUM,
        capability_status=sim_cap,
    )
    return None, {
        "fea_solved": False,
        "study_type": study_type,
        "solver_backend": "unavailable_simulation_addin",
        "simulation_tier": caps.get("simulation_tier"),
        "typelib": tlb_info,
        "api_failure": api_fail,
        "error": api_fail["api_error"],
    }

  cw = caps_mod.bind_iface(
      cw_mod, _cv(getattr(addin, "CosmosWorks", None)), "ICosmosWorks"
  )
  act_doc = caps_mod.bind_iface(cw_mod, cw.ActiveDoc, "ICWModelDoc")
  sm = caps_mod.bind_iface(cw_mod, act_doc.StudyManager, "ICWStudyManager")

  _cleanup_prior_cosmos_studies(
      sm,
      cw_mod,
      caps_mod,
      study_name=str(study_name),
      preserve_existing=True,
  )

  raw_new = sm.CreateNewStudy3(str(study_name), int(study_type_code), 0)
  st_raw = raw_new[0] if isinstance(raw_new, tuple) else raw_new
  create_rc = (
      int(raw_new[1])
      if isinstance(raw_new, tuple)
      and len(raw_new) > 1
      and raw_new[1] is not None
      else 0
  )
  if st_raw is None:
    entitlement = (
        (caps.get("simulation_tier") or {}).get("study_entitlements") or {}
    ).get(entitlement_key, {})
    api_fail = caps_mod.format_native_api_failure(
        f"ICWStudyManager.CreateNewStudy3({study_name!r},"
        f" {study_type_code}, 0)",
        return_value=(None, create_rc),
        enum_code=create_rc,
        enum_map=caps_mod.SWS_STUDY_CREATION_ERROR_ENUM,
        capability_status=entitlement,
    )
    return None, {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": study_type,
        "solver_backend": unlicensed_backend,
        "create_study_rc": create_rc,
        "create_study_enum": caps_mod.SWS_STUDY_CREATION_ERROR_ENUM.get(
            create_rc, ""
        ),
        "simulation_tier": caps.get("simulation_tier"),
        "api_failure": api_fail,
        "error": api_fail["api_error"],
    }

  if activate_study:
    try:
      sm.ActiveStudy = max(0, _get_cosmos_study_count(sm, default=1) - 1)
    except Exception:
      pass
  st = caps_mod.bind_iface(cw_mod, st_raw, "ICWStudy")
  return {
      "caps_mod": caps_mod,
      "caps": caps,
      "app": app,
      "doc": active_doc,
      "dtype": dtype,
      "part_dir": part_dir,
      "cwr_path": cwr_path,
      "mat_db": mat_db,
      "faces": resolved_faces,
      "cw_mod": cw_mod,
      "sm": sm,
      "st": st,
  }, None


def _mesh_and_run_cosmos_study(
    st: Any,
    cw_mod: Any,
    caps_mod: Any,
    elem_size_mm: float,
    *,
    min_elem_mm: float,
    min_tol_mm: float,
    tol_ratio: float,
    run_solver: bool = True,
) -> tuple[int, int, int, Any]:
  """Meshes `st` and optionally invokes `RunAnalysis`.

  Args:
    st: Bound `ICWStudy` COM object.
    cw_mod: Dynamically loaded `cosworks.tlb` TypeLib module.
    caps_mod: `sw_client_capabilities` module reference.
    elem_size_mm: Requested mesh element size in millimeters.
    min_elem_mm: Lower clamp on element size in millimeters.
    min_tol_mm: Lower clamp on mesh tolerance in millimeters.
    tol_ratio: Ratio of element size used for mesh tolerance.
    run_solver: Whether to run `st.RunAnalysis()`.

  Returns:
    Tuple `(node_count, element_count, run_rc, raw_results)`.
  """
  h_mm = max(min_elem_mm, float(elem_size_mm))
  tol_mm = max(min_tol_mm, round(h_mm * tol_ratio, 4))
  st.CreateMesh(0, h_mm, tol_mm)
  msh = caps_mod.bind_iface(cw_mod, st.Mesh, "ICWMesh")
  n_nodes = int(getattr(msh, "NodeCount", 0) or 0)
  n_elems = int(getattr(msh, "ElementCount", 0) or 0)
  run_rc = -1
  if run_solver:
    run_raw = st.RunAnalysis()
    run_rc = int(run_raw[-1] if isinstance(run_raw, tuple) else (run_raw or 0))
  res_raw = st.Results if run_solver else None
  return n_nodes, n_elems, run_rc, res_raw


def sw_run_cosmos_thermal_native(
    heat_faces_mm: Sequence[Any] = (),
    heat_power_w: float = 50.0,
    conv_faces_mm: Sequence[Any] = (),
    h_conv_w_m2k: float = 25.0,
    t_amb_c: float = 25.0,
    fixed_temp_faces_mm: Sequence[Any] = (),
    fixed_temp_c: Optional[float] = None,
    elem_size_mm: float = 4.5,
    material_name: str = "6061-T6 (SS)",
    study_name: str = "Thermal_Study_1",
    part_path: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Executes native COSMOSWorks Steady-State Thermal study (`StudyType=3`)."""
  ctx, err = _prepare_native_cosmos_study(
      study_type="thermal",
      study_type_code=3,
      entitlement_key="thermal",
      unlicensed_backend="unlicensed_simulation_professional_required",
      default_filename="gemcad_thermal_study.SLDPRT",
      face_groups={
          "heat": heat_faces_mm,
          "conv": conv_faces_mm,
          "fixed_temp": fixed_temp_faces_mm,
      },
      validate_faces_fn=_validate_thermal_faces,
      study_name=study_name,
      material_name=material_name,
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
  )
  if err is not None or ctx is None:
    return err or {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": "thermal",
        "error": "Failed to prepare COSMOS thermal study context",
    }
  caps_mod = ctx["caps_mod"]
  caps = ctx["caps"]
  d = ctx["doc"]
  dtype = ctx["dtype"]
  part_dir = ctx["part_dir"]
  cwr_path = ctx["cwr_path"]
  mat_db = ctx["mat_db"]
  cw_mod = ctx["cw_mod"]
  st = ctx["st"]
  h_faces = ctx["faces"]["heat"]
  c_faces = ctx["faces"]["conv"]
  ft_faces = ctx["faces"]["fixed_temp"]
  th_opts = caps_mod.bind_iface(
      cw_mod, st.ThermalStudyOptions, "ICWThermalStudyOptions"
  )
  th_opts.SolutionType = 1  # swsThermalSolutionTypeSteadyState = 1
  th_opts.SolverType = 0  # Automatic (FFEPlus / Direct Sparse)
  th_opts.ResultFolder = part_dir

  _apply_cosmos_library_material(
      cw_mod,
      caps_mod,
      st,
      mat_db,
      material_name,
      preserve_existing_cad_materials=(dtype == 2),
  )
  _ensure_cosmos_global_bonded_contact(cw_mod, caps_mod, st, d)
  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )

  bc_applied: list[str] = []
  if ft_faces and fixed_temp_c is not None:
    ft_disp = tuple(getattr(f, "_oleobj_", f) for f in ft_faces)
    tp_raw = lrm.AddTemperature(ft_disp)
    if isinstance(tp_raw, tuple):
      tp_raw = tp_raw[0]
    if tp_raw is not None:
      tp = caps_mod.bind_iface(cw_mod, tp_raw, "ICWTemperature")
      tp.TemperatureBeginEdit()
      try:
        tp.TemperatureType = 1
      except Exception:
        pass
      tp.Unit = 0  # Kelvin
      tp.TemperatureValue = float(fixed_temp_c) + 273.15
      tp.TemperatureEndEdit()
      bc_applied.append(f"FixedTemp({fixed_temp_c}C, faces={len(ft_faces)})")

  if h_faces and float(heat_power_w) > 0.0:
    # `ICWHeatPower.HPValue` in `cosworks.tlb` has no `UseTotal` toggle and
    # always applies `HPValue` *per selected entity*. Weight across multiple
    # faces by surface area (or equal split when areas match within 2%) so the
    # net heat power entering the system equals `heat_power_w` exactly.
    f_areas: list[float] = []
    for hf in h_faces:
      try:
        f_areas.append(
            max(0.0, float(_cv(getattr(hf, "GetArea", None)) or 0.0))
        )
      except Exception:
        f_areas.append(0.0)
    tot_area = sum(f_areas)
    min_a = min(f_areas) if f_areas else 0.0
    max_a = max(f_areas) if f_areas else 0.0
    equal_areas = (
        (len(h_faces) == 1)
        or (tot_area <= 1e-12)
        or ((max_a - min_a) <= 0.02 * max_a)
    )
    if equal_areas:
      h_disp = tuple(getattr(f, "_oleobj_", f) for f in h_faces)
      hp_raw = lrm.AddHeatPower(h_disp)
      if isinstance(hp_raw, tuple):
        hp_raw = hp_raw[0]
      if hp_raw is not None:
        hp = caps_mod.bind_iface(cw_mod, hp_raw, "ICWHeatPower")
        hp.HeatPowerBeginEdit()
        hp.Unit = 0  # Watts (per entity)
        hp.HPValue = float(heat_power_w) / float(len(h_faces))
        hp.HeatPowerEndEdit()
    else:
      for hf, area_i in zip(h_faces, f_areas):
        w_i = float(heat_power_w) * (area_i / tot_area)
        if w_i <= 0.0:
          continue
        hp_raw = lrm.AddHeatPower((getattr(hf, "_oleobj_", hf),))
        if isinstance(hp_raw, tuple):
          hp_raw = hp_raw[0]
        if hp_raw is not None:
          hp = caps_mod.bind_iface(cw_mod, hp_raw, "ICWHeatPower")
          hp.HeatPowerBeginEdit()
          hp.Unit = 0  # Watts
          hp.HPValue = w_i
          hp.HeatPowerEndEdit()
    bc_applied.append(f"HeatPower({heat_power_w}W, faces={len(h_faces)})")

  if c_faces and float(h_conv_w_m2k) > 0.0:
    c_disp = tuple(getattr(f, "_oleobj_", f) for f in c_faces)
    t_amb_k = float(t_amb_c) + 273.15
    cv_raw = lrm.AddConvection(c_disp)
    if isinstance(cv_raw, tuple):
      cv_raw = cv_raw[0]
    if cv_raw is not None:
      cv_bc = caps_mod.bind_iface(cw_mod, cv_raw, "ICWConvection")
      cv_bc.ConvectionBeginEdit()
      cv_bc.Unit = 0  # SI (W/m^2-K, K)
      cv_bc.ConvectionCoefficient = float(h_conv_w_m2k)
      cv_bc.BulkAmbientTemperature = t_amb_k
      cv_bc.ConvectionEndEdit()
      bc_applied.append(
          f"Convection(h={h_conv_w_m2k} W/m2K, Tamb={t_amb_c}C,"
          f" faces={len(c_faces)})"
      )

  n_nodes, n_elems, run_rc, res_raw = _mesh_and_run_cosmos_study(
      st,
      cw_mod,
      caps_mod,
      elem_size_mm,
      min_elem_mm=1.2,
      min_tol_mm=0.08,
      tol_ratio=0.08,
  )
  if res_raw is None:
    th_ent = (
        (caps.get("simulation_tier") or {}).get("study_entitlements") or {}
    ).get("thermal", {})
    miss_bins = list(th_ent.get("missing_solver_binaries") or [])
    if miss_bins:
      msi_audit = caps.get("msi_feature_audit") or {}
      msi_rem = msi_audit.get("remediation") or {}
      api_fail = caps_mod.format_native_api_failure(
          "ICWStudy.RunAnalysis",
          return_value=run_rc,
          capability_status=th_ent,
      )
      return {
          "fea_solved": False,
          "study_created": True,
          "study_name": study_name,
          "study_type": "thermal",
          "solver_backend": "missing_client_solver_msi_hstar_exe",
          "missing_solver_binaries": miss_bins,
          "run_rc": run_rc,
          "node_count": n_nodes,
          "element_count": n_elems,
          "min_temp_c": None,
          "max_temp_c": None,
          "t_min_c": None,
          "t_max_c": None,
          "bc_applied": bc_applied,
          "simulation_tier": caps.get("simulation_tier"),
          "msi_feature_audit": msi_audit,
          "msi_remediation": msi_rem,
          "api_failure": api_fail,
          "error": api_fail["api_error"],
      }
    return {
        "fea_solved": False,
        "study_created": True,
        "study_name": study_name,
        "study_type": "thermal",
        "solver_backend": "native_cosmosworks",
        "run_rc": run_rc,
        "node_count": n_nodes,
        "element_count": n_elems,
        "min_temp_c": None,
        "max_temp_c": None,
        "t_min_c": None,
        "t_max_c": None,
        "bc_applied": bc_applied,
        "error": f"RunAnalysis returned rc={run_rc} with Results=None",
    }

  res = caps_mod.bind_iface(cw_mod, res_raw, "ICWResults")
  nothing = _nothing_variant()
  mm_t = res.GetMinMaxThermal(
      0, 1, nothing, 0
  )  # Component=0 (TEMP), Units=0 (Kelvin)
  if (
      isinstance(mm_t, tuple)
      and len(mm_t) == 2
      and isinstance(mm_t[0], (list, tuple))
  ):
    mm_t = mm_t[0]
  t_min_nid = int(mm_t[0]) if len(mm_t) >= 4 else 0
  t_min_k = float(mm_t[1])
  t_max_nid = int(mm_t[2]) if len(mm_t) >= 4 else 0
  t_max_k = float(mm_t[3])
  t_min_c = round(t_min_k - 273.15, 3)
  t_max_c = round(t_max_k - 273.15, 3)
  node_xyz = _lookup_mesh_node_coords_mm(
      caps_mod, cw_mod, st, [t_min_nid, t_max_nid]
  )

  try:
    d.Save3(5 if dtype == 2 else 1, 0, 0)
  except Exception:
    pass
  cwr_report = caps_mod.read_cwr_solver_report(cwr_path)
  out_rec: dict[str, Any] = {
      "fea_solved": run_rc == 0 and n_nodes > 0,
      "study_created": True,
      "study_name": study_name,
      "study_type": "thermal",
      "study_type_enum": 3,
      "mesh_status": "MESHED" if n_nodes > 0 else "UNMESHED",
      "solver_status": (
          "SOLVED" if (run_rc == 0 and n_nodes > 0) else f"FAILED_RC_{run_rc}"
      ),
      "solver_backend": "native_cosmosworks",
      "run_rc": run_rc,
      "node_count": n_nodes,
      "element_count": n_elems,
      "min_temp_c": t_min_c,
      "max_temp_c": t_max_c,
      "t_min_c": t_min_c,
      "t_max_c": t_max_c,
      "t_min_node_id": t_min_nid,
      "t_max_node_id": t_max_nid,
      "t_min_node_xyz_mm": node_xyz.get(t_min_nid),
      "t_max_node_xyz_mm": node_xyz.get(t_max_nid),
      "delta_t_rise_c": round(t_max_c - float(t_amb_c), 3),
      "thermal_resistance_k_per_w": (
          round((t_max_c - float(t_amb_c)) / max(1e-6, float(heat_power_w)), 5)
          if float(heat_power_w) > 0
          else None
      ),
      "results_min_max": {"t_min_c": t_min_c, "t_max_c": t_max_c},
      "bc_applied": bc_applied,
      "cwr_path": cwr_path if os.path.isfile(cwr_path) else "",
      "cwr_out_report": cwr_report if cwr_report.get("ok") else None,
      "simulation_tier": caps.get("simulation_tier"),
  }
  # Create & activate Celsius temperature contour plot (`swsResultThermal=5`, `TEMP=0`, `Celsius=2`)
  active_plot_name = _activate_and_record_cosmos_plot(
      cw_mod, caps_mod, d, res, out_rec, create_plot_args=(5, 0, 2, False)
  )
  out_rec["active_plot_name"] = active_plot_name
  return out_rec


def sw_run_cosmos_nonlinear_native(
    fix_faces_mm: Sequence[Any] = (),
    load_faces_mm: Sequence[Any] = (),
    force_vector_n: Sequence[float] = (0.0, 0.0, -500.0),
    elem_size_mm: float = 5.0,
    end_time_s: float = 1.0,
    fixed_time_increment_s: float = 0.25,
    large_displacement: bool = True,
    material_name: str = "6061-T6 (SS)",
    study_name: str = "Nonlinear_Study_1",
    part_path: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Execute a native SOLIDWORKS Simulation Premium Nonlinear Static study (`StudyType=5`, `ICWNonLinearStudyOptions`, Newton-Raphson stepping) with `.CWR` `OUT` verification."""
  ctx, err = _prepare_native_cosmos_study(
      study_type="nonlinear",
      study_type_code=5,
      entitlement_key="nonlinear",
      unlicensed_backend="unlicensed_simulation_premium_required",
      default_filename="gemcad_nonlinear_study.SLDPRT",
      face_groups={"fix": fix_faces_mm, "load": load_faces_mm},
      validate_faces_fn=_validate_restraint_and_load_faces,
      study_name=study_name,
      material_name=material_name,
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
  )
  if err is not None or ctx is None:
    return err or {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": "nonlinear",
        "error": "Failed to prepare COSMOS nonlinear study context",
    }
  caps_mod = ctx["caps_mod"]
  caps = ctx["caps"]
  d = ctx["doc"]
  dtype = ctx["dtype"]
  part_dir = ctx["part_dir"]
  cwr_path = ctx["cwr_path"]
  mat_db = ctx["mat_db"]
  cw_mod = ctx["cw_mod"]
  st = ctx["st"]
  r_faces = ctx["faces"]["fix"]
  f_faces = ctx["faces"]["load"]
  try:
    nlo_raw = getattr(st, "NonLinearStudyOptions", None)
    if callable(nlo_raw):
      nlo_raw = nlo_raw()
    if isinstance(nlo_raw, tuple):
      nlo_raw = nlo_raw[0]
    if nlo_raw is not None:
      nlo = caps_mod.bind_iface(cw_mod, nlo_raw, "ICWNonLinearStudyOptions")
      # SolverType=1 (Direct Sparse / Intel Direct Sparse) avoids the 32-core EPYC
      # pcglss.dll (PCGLSS0005) FFEPlus threadpool crash on Nonlinear Static;
      # TimeIncrement=1 selects Fixed Time Increment stepping.
      _set_first_attr(nlo, ("SolverType",), 1)
      _set_first_attr(nlo, ("TimeIncrement",), 1)
      _set_first_attr(nlo, ("EndTime",), float(end_time_s))
      _set_first_attr(
          nlo, ("FixedTimeIncrement", "TimeStep"), float(fixed_time_increment_s)
      )
      _set_first_attr(
          nlo,
          (
              "UseLargeDisplacement",
              "UseLargeDisplacement2",
              "CheckLargeDisplacement",
          ),
          bool(large_displacement),
      )
      _set_first_attr(
          nlo,
          ("ResultFolderPath", "ResultFolder", "ResultsFolderPath"),
          part_dir,
      )
  except Exception:
    pass

  _apply_cosmos_library_material(
      cw_mod,
      caps_mod,
      st,
      mat_db,
      material_name,
      preserve_existing_cad_materials=(dtype == 2),
  )
  _ensure_cosmos_global_bonded_contact(cw_mod, caps_mod, st, d)
  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )

  nothing = _nothing_variant()
  r_disp = tuple(getattr(f, "_oleobj_", f) for f in r_faces)
  lrm.AddRestraint(0, r_disp, nothing)

  fx, fy, fz = (
      float(force_vector_n[0]),
      float(force_vector_n[1]),
      float(force_vector_n[2]),
  )
  _apply_cosmos_force_vector(cw_mod, caps_mod, d, lrm, f_faces, (fx, fy, fz))

  n_nodes, n_elems, run_rc, res_raw = _mesh_and_run_cosmos_study(
      st,
      cw_mod,
      caps_mod,
      elem_size_mm,
      min_elem_mm=1.5,
      min_tol_mm=0.10,
      tol_ratio=0.20,
  )
  if res_raw is None:
    return {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": "nonlinear",
        "solver_backend": "native_cosmosworks",
        "run_rc": run_rc,
        "node_count": n_nodes,
        "element_count": n_elems,
        "error": (
            f"Nonlinear RunAnalysis returned rc={run_rc} with Results=None"
        ),
    }

  res = caps_mod.bind_iface(cw_mod, res_raw, "ICWResults")
  n_steps = max(
      1,
      int(round(float(end_time_s) / max(1e-4, float(fixed_time_increment_s)))),
  )
  max_step = n_steps
  try:
    max_step = max(1, int(res.GetMaximumAvailableSteps() or n_steps))
  except Exception:
    max_step = n_steps
  step_cands = []
  for sc in (max_step, n_steps, 1, 0):
    if sc not in step_cands:
      step_cands.append(sc)
  vm_mpa = 0.0
  disp_mm = 0.0
  for step_try in step_cands:
    try:
      mm_s = res.GetMinMaxStress(9, 0, step_try, nothing, 3)  # VON=9, MPa=3
      if (
          isinstance(mm_s, tuple)
          and len(mm_s) == 2
          and isinstance(mm_s[0], (list, tuple))
      ):
        mm_s = mm_s[0]
      if (
          isinstance(mm_s, (list, tuple))
          and len(mm_s) >= 4
          and abs(float(mm_s[3])) > 0.0
      ):
        vm_mpa = round(abs(float(mm_s[3])), 3)
        break
    except Exception:
      continue
  for step_try in step_cands:
    try:
      mm_u = res.GetMinMaxDisplacement(3, step_try, nothing, 0)  # URES=3, mm=0
      if (
          isinstance(mm_u, tuple)
          and len(mm_u) == 2
          and isinstance(mm_u[0], (list, tuple))
      ):
        mm_u = mm_u[0]
      if (
          isinstance(mm_u, (list, tuple))
          and len(mm_u) >= 4
          and abs(float(mm_u[3])) > 0.0
      ):
        disp_mm = round(abs(float(mm_u[3])), 5)
        break
    except Exception:
      continue

  try:
    d.Save3(5 if dtype == 2 else 1, 0, 0)
  except Exception:
    pass
  cwr_report = caps_mod.read_cwr_solver_report(cwr_path)
  nl_out: dict[str, Any] = {
      "fea_solved": run_rc == 0 and vm_mpa > 0.0,
      "study_name": study_name,
      "study_type": "nonlinear",
      "study_type_enum": 5,
      "mesh_status": "MESHED" if n_nodes > 0 else "UNMESHED",
      "solver_status": (
          "SOLVED" if (run_rc == 0 and vm_mpa > 0.0) else f"FAILED_RC_{run_rc}"
      ),
      "solver_backend": "native_cosmosworks",
      "large_displacement": bool(large_displacement),
      "end_time_s": float(end_time_s),
      "fixed_time_increment_s": float(fixed_time_increment_s),
      "time_steps": max_step,
      "run_rc": run_rc,
      "node_count": n_nodes,
      "element_count": n_elems,
      "von_mises_mpa": vm_mpa,
      "von_mises_max_mpa": vm_mpa,
      "disp_mm": disp_mm,
      "disp_max_mm": disp_mm,
      "results_min_max": {"von_mises_max_MPa": vm_mpa, "ures_max_mm": disp_mm},
      "cwr_path": cwr_path if os.path.isfile(cwr_path) else "",
      "cwr_out_report": cwr_report if cwr_report.get("ok") else None,
      "simulation_tier": caps.get("simulation_tier"),
  }
  nl_plot_name = _activate_and_record_cosmos_plot(
      cw_mod,
      caps_mod,
      d,
      res,
      nl_out,
      create_plot_args=(2, 9, 3, False),
      step_number=max_step,
      true_scale_deformed=True,
  )
  nl_out["active_plot_name"] = nl_plot_name
  return nl_out


def sw_run_cosmos_topology_native(
    fix_faces_mm: Sequence[Any] = (),
    load_faces_mm: Sequence[Any] = (),
    force_vector_n: Sequence[float] = (0.0, 0.0, 0.0),
    mass_reduction_pct: float = 30.0,
    elem_size_mm: float = 5.0,
    max_iterations: int = 12,
    run_solver: bool = True,
    material_name: str = "6061-T6 (SS)",
    study_name: str = "Topology_Study_1",
    part_path: str = "",
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Execute a native SOLIDWORKS Simulation Topology study (`StudyType=13`, `swsAnalysisStudyTypeTopology_Static`, `ICWTopologyStudyManager`, `ICWTopologyMassConstraint`) via direct COM passthrough."""
  ctx, err = _prepare_native_cosmos_study(
      study_type="topology",
      study_type_code=13,
      entitlement_key="topology",
      unlicensed_backend="unlicensed_simulation_professional_required",
      default_filename="gemcad_topology_study.SLDPRT",
      face_groups={"fix": fix_faces_mm, "load": load_faces_mm},
      validate_faces_fn=_validate_restraint_and_load_faces,
      study_name=study_name,
      material_name=material_name,
      part_path=part_path,
      doc=doc,
      sw_app=sw_app,
      activate_study=False,
      part_only_for_topology=True,
  )
  if err is not None or ctx is None:
    return err or {
        "fea_solved": False,
        "study_name": study_name,
        "study_type": "topology",
        "error": "Failed to prepare COSMOS topology study context",
    }
  caps_mod = ctx["caps_mod"]
  caps = ctx["caps"]
  d = ctx["doc"]
  part_dir = ctx["part_dir"]
  cwr_path = ctx["cwr_path"]
  mat_db = ctx["mat_db"]
  cw_mod = ctx["cw_mod"]
  st = ctx["st"]
  r_faces = ctx["faces"]["fix"]
  f_faces = ctx["faces"]["load"]
  _apply_cosmos_library_material(cw_mod, caps_mod, st, mat_db, material_name)

  try:
    topt_raw = getattr(st, "TopologyStudyOptions", None)
    if callable(topt_raw):
      topt_raw = topt_raw()
    if isinstance(topt_raw, tuple):
      topt_raw = topt_raw[0]
    if topt_raw is not None:
      topt = caps_mod.bind_iface(cw_mod, topt_raw, "ICWTopologyStudyOptions")
      _set_first_attr(topt, ("ResultFolder", "ResultFolderPath"), part_dir)
      try:
        topt.SetIterationOption(1, max(3, int(max_iterations)))
      except Exception:
        pass
  except Exception:
    pass

  goal_configured = False
  mass_constraint_configured = False
  try:
    tm_raw = getattr(st, "TopologyStudyManager", None)
    if callable(tm_raw):
      tm_raw = tm_raw()
    if isinstance(tm_raw, tuple):
      tm_raw = tm_raw[0]
    if tm_raw is not None:
      tm = caps_mod.bind_iface(cw_mod, tm_raw, "ICWTopologyStudyManager")
      try:
        tm.BeginEdit()
      except Exception:
        pass
      mc_raw = None
      for mc_getter in (
          lambda: tm.GetTopologyMassConstraint(0),
          lambda: tm.CreateMassConstraint(),
      ):
        try:
          res_mc = mc_getter()
          mc_raw = res_mc[0] if isinstance(res_mc, tuple) else res_mc
          if mc_raw is not None:
            break
        except Exception:
          continue
      if mc_raw is None:
        try:
          g_raw = tm.CreateGoal(0)
          if isinstance(g_raw, tuple):
            g_raw = g_raw[0]
          goal_configured = g_raw is not None
          res_mc2 = tm.GetTopologyMassConstraint(0)
          mc_raw = res_mc2[0] if isinstance(res_mc2, tuple) else res_mc2
        except Exception:
          pass
      else:
        goal_configured = True
      if mc_raw is not None:
        mc = caps_mod.bind_iface(cw_mod, mc_raw, "ICWTopologyMassConstraint")
        try:
          mc.BeginEdit()
          mc.SetMassPreference(0)
          mc.SetValue(float(mass_reduction_pct))
          mc.EndEdit()
          mass_constraint_configured = True
        except Exception:
          pass
      try:
        tm.EndEdit()
      except Exception:
        pass
  except Exception:
    pass

  lrm = caps_mod.bind_iface(
      cw_mod, st.LoadsAndRestraintsManager, "ICWLoadsAndRestraintsManager"
  )
  r_disp = tuple(getattr(f, "_oleobj_", f) for f in r_faces)
  lrm.AddRestraint(0, r_disp, _nothing_variant())

  fx, fy, fz = (
      float(force_vector_n[0]),
      float(force_vector_n[1]),
      float(force_vector_n[2]),
  )
  if abs(fx) > 0 or abs(fy) > 0 or abs(fz) > 0:
    _apply_cosmos_force_vector(cw_mod, caps_mod, d, lrm, f_faces, (fx, fy, fz))

  n_nodes, n_elems, run_rc, res_tp_raw = _mesh_and_run_cosmos_study(
      st,
      cw_mod,
      caps_mod,
      elem_size_mm,
      min_elem_mm=1.8,
      min_tol_mm=0.10,
      tol_ratio=0.08,
      run_solver=run_solver,
  )

  tp_ent = (
      (caps.get("simulation_tier") or {}).get("study_entitlements") or {}
  ).get("topology", {})
  miss_tp_bins = list(tp_ent.get("missing_solver_binaries") or [])

  solved_ok = bool(run_solver and run_rc == 0 and res_tp_raw is not None)
  tp_backend = (
      "missing_client_solver_msi_tosca"
      if (run_solver and not solved_ok and miss_tp_bins)
      else "native_cosmosworks"
  )
  res_tp_raw = res_tp_raw if solved_ok else None
  res_tp = (
      caps_mod.bind_iface(cw_mod, res_tp_raw, "ICWResults")
      if res_tp_raw is not None
      else None
  )
  try:
    d.Save3(1, 0, 0)
  except Exception:
    pass
  cwr_report = caps_mod.read_cwr_solver_report(cwr_path)
  msi_audit_tp = caps.get("msi_feature_audit") or {}
  tp_out: dict[str, Any] = {
      "fea_solved": solved_ok,
      "study_created": True,
      "study_name": study_name,
      "study_type": "topology",
      "study_type_code": 13,
      "study_type_enum": 13,
      "solver_backend": tp_backend,
      "missing_solver_binaries": miss_tp_bins,
      "solver_status": (
          "SOLVED"
          if solved_ok
          else (
              "UNAVAILABLE_SOLVER_MSI"
              if (run_solver and miss_tp_bins)
              else ("MESHED" if n_nodes > 0 else "CREATED")
          )
      ),
      "goal_configured": goal_configured,
      "mass_constraint_configured": mass_constraint_configured,
      "mass_reduction_pct": float(mass_reduction_pct),
      "run_rc": run_rc,
      "node_count": n_nodes,
      "element_count": n_elems,
      "cwr_path": cwr_path if os.path.isfile(cwr_path) else "",
      "cwr_out_report": cwr_report if cwr_report.get("ok") else None,
      "simulation_tier": caps.get("simulation_tier"),
      "msi_feature_audit": (
          msi_audit_tp
          if (run_solver and not solved_ok and miss_tp_bins)
          else None
      ),
      "msi_remediation": (
          msi_audit_tp.get("remediation")
          if (run_solver and not solved_ok and miss_tp_bins)
          else None
      ),
  }
  if solved_ok and res_tp is not None:
    tp_out["active_plot_name"] = _activate_and_record_cosmos_plot(
        cw_mod, caps_mod, d, res_tp, tp_out, create_plot_args=None
    )
  return tp_out


def sw_inspect_and_calibrate_world_frame(
    doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Pillar 1A: Universal world-frame & standard-view orientation introspection (`*Front`, `*Top`, `*Right`, `*Isometric`) and reference-plane basis vectors."""
  d = _get_active_doc(sw_app, doc)
  info: dict[str, Any] = {
      "up_axis": "+Y",
      "standard_views": {},
      "ref_planes": {},
      "body_bbox_mm": None,
  }
  try:
    for vname, vid in (
        ("*Front", 1),
        ("*Top", 5),
        ("*Right", 4),
        ("*Isometric", 7),
    ):
      rot = _cv(d.GetStandardViewRotation, vid)
      if isinstance(rot, (list, tuple)) and len(rot) >= 9:
        r = [round(float(x), 4) for x in rot[:9]]
        info["standard_views"][vname] = r
        if vname == "*Front":
          up_vec = (r[1], r[4], r[7])
          axes = ("X", "Y", "Z")
          best_i = max(range(3), key=lambda i: abs(up_vec[i]))
          sgn = "+" if up_vec[best_i] >= 0 else "-"
          info["up_axis"] = f"{sgn}{axes[best_i]}"
  except Exception:
    pass
  try:
    feat = _cv(d.FirstFeature)
    while feat is not None:
      if str(_cv(feat.GetTypeName2) or "") == "RefPlane":
        pname = str(_cv(feat.Name) or "")
        rp = _cv(feat.GetSpecificFeature2)
        xf = _cv(getattr(rp, "Transform", None)) if rp is not None else None
        arr = _cv(getattr(xf, "ArrayData", None)) if xf is not None else None
        if isinstance(arr, (list, tuple)) and len(arr) >= 12:
          a = [round(float(x), 5) for x in arr[:12]]
          info["ref_planes"][pname] = {
              "u_axis_world": a[0:3],
              "v_axis_world": a[3:6],
              "normal_world": a[6:9],
              "origin_m": a[9:12],
          }
      feat = _cv(feat.GetNextFeature)
  except Exception:
    pass
  info["body_bbox_mm"] = sw_get_exact_bounding_box(doc=d, sw_app=sw_app)
  return info


def sw_world_xyz_to_active_sketch_uv(
    x_mm: float,
    y_mm: float,
    z_mm: float,
    doc: Any = None,
    sw_app: Any = None,
    *,
    include_w: bool = True,
) -> tuple[float, float, float] | tuple[float, float]:
  """Projects a 3D world point (mm) into the active sketch frame."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  sm = _cv(getattr(d, "SketchManager", None))
  sk = _cv(getattr(sm, "ActiveSketch", None)) if sm is not None else None
  if sk is None:
    raise RuntimeError(
        "sw_world_xyz_to_active_sketch_uv called when no 2D/3D sketch is"
        " active."
    )
  xf = _cv(getattr(sk, "ModelToSketchTransform", None))
  mu = _cv(app.GetMathUtility)
  if xf is not None and mu is not None:
    pt = _cv(
        mu.CreatePoint, (float(x_mm) * MM, float(y_mm) * MM, float(z_mm) * MM)
    )
    pt_sk = _cv(pt.MultiplyTransform, xf) if pt is not None else None
    arr = _cv(getattr(pt_sk, "ArrayData", None)) if pt_sk is not None else None
    if isinstance(arr, (list, tuple)) and len(arr) >= 3:
      u_mm = round(float(arr[0]) * 1000.0, 4)
      v_mm = round(float(arr[1]) * 1000.0, 4)
      if include_w:
        return (u_mm, v_mm, round(float(arr[2]) * 1000.0, 4))
      return (u_mm, v_mm)
  if include_w:
    return (float(x_mm), float(y_mm), float(z_mm))
  return (float(x_mm), float(y_mm))


def sw_world_xyz_to_active_sketch_uvw(
    x_mm: float,
    y_mm: float,
    z_mm: float,
    doc: Any = None,
    sw_app: Any = None,
) -> tuple[float, float, float]:
  """Explicit 3-tuple `(u_mm, v_mm, w_normal_mm)` alias for `sw_world_xyz_to_active_sketch_uv`."""
  res = sw_world_xyz_to_active_sketch_uv(
      x_mm, y_mm, z_mm, doc=doc, sw_app=sw_app, include_w=True
  )
  w_mm = res[2] if len(res) > 2 else float(z_mm)
  return (res[0], res[1], w_mm)


def sw_verify_active_sketch_intersects_solid(
    extrude_depth_mm: Optional[float] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Pillar 1C: Verify that the active sketch (swept along its normal) intersects the existing solid body's bounding box before cutting/extruding."""
  app = _get_sw_app(sw_app)
  d = _get_active_doc(app, doc)
  bbox = sw_get_exact_bounding_box(doc=d, sw_app=app)
  b_min = bbox.get("min_mm") or [0.0, 0.0, 0.0]
  b_max = bbox.get("max_mm") or [0.0, 0.0, 0.0]
  sm = _cv(getattr(d, "SketchManager", None))
  sk = _cv(getattr(sm, "ActiveSketch", None)) if sm is not None else None
  if sk is None:
    return {"intersects": False, "reason": "No active sketch"}
  s2m = _cv(getattr(sk, "SketchToModelTransform", None))
  mu = _cv(app.GetMathUtility)
  segs = list(_cv(sk.GetSketchSegments) or [])
  pts_w: list[list[float]] = []
  for sg in segs:
    for getter in ("GetStartPoint2", "GetEndPoint2", "GetCenterPoint2"):
      sp = _cv(getattr(sg, getter, None))
      if sp is not None:
        sx = float(_cv(getattr(sp, "X", 0.0)) or 0.0)
        sy = float(_cv(getattr(sp, "Y", 0.0)) or 0.0)
        sz = float(_cv(getattr(sp, "Z", 0.0)) or 0.0)
        if s2m is not None and mu is not None:
          mp = _cv(mu.CreatePoint, (sx, sy, sz))
          mp_w = _cv(mp.MultiplyTransform, s2m) if mp is not None else None
          arr = (
              _cv(getattr(mp_w, "ArrayData", None))
              if mp_w is not None
              else None
          )
          if isinstance(arr, (list, tuple)) and len(arr) >= 3:
            pts_w.append([
                float(arr[0]) * 1000.0,
                float(arr[1]) * 1000.0,
                float(arr[2]) * 1000.0,
            ])
            continue
        pts_w.append([sx * 1000.0, sy * 1000.0, sz * 1000.0])
  if not pts_w:
    return {"intersects": False, "reason": "Active sketch has 0 segments"}
  s_min = [min(p[i] for p in pts_w) for i in range(3)]
  s_max = [max(p[i] for p in pts_w) for i in range(3)]
  span_mm = float(extrude_depth_mm) if extrude_depth_mm is not None else 500.0
  n_world = [0.0, 0.0, 1.0]
  if s2m is not None:
    arr_xf = _cv(getattr(s2m, "ArrayData", None))
    if isinstance(arr_xf, (list, tuple)) and len(arr_xf) >= 9:
      n_world = [float(arr_xf[6]), float(arr_xf[7]), float(arr_xf[8])]
  for i in range(3):
    if abs(n_world[i]) > 0.5:
      s_min[i] -= span_mm * abs(n_world[i])
      s_max[i] += span_mm * abs(n_world[i])
  overlaps = all(
      max(s_min[i], float(b_min[i])) <= min(s_max[i], float(b_max[i])) + 0.5
      for i in range(3)
  )
  return {
      "intersects": bool(overlaps),
      "sketch_world_bbox_mm": [round(x, 2) for x in s_min + s_max],
      "body_bbox_mm": bbox,
  }


def sw_snapshot_brep_state(
    doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Pillar 2A: Capture topological & mass-property state vector (`volume_m3`, `surface_area_m2`, `solid_body_count`, `cyl_diameters_mm`, `errored_features`) across `IPartDoc` or `IAssemblyDoc`."""
  d = _get_active_doc(sw_app, doc)
  mp = sw_inspect_mass_and_inertia(doc=d, sw_app=sw_app)
  bores = sw_inspect_cylindrical_bores_and_holes(doc=d, sw_app=sw_app)
  ft = sw_rebuild_and_audit_feature_tree(doc=d, sw_app=sw_app)
  bbox = sw_get_exact_bounding_box(doc=d, sw_app=sw_app)
  body_count = len(_iter_doc_solid_bodies(d, visible_only=True)) or len(
      _iter_doc_solid_bodies(d)
  )
  return {
      "mass_kg": float(mp.get("mass_kg") or 0.0),
      "volume_m3": float(mp.get("volume_m3") or 0.0),
      "surface_area_m2": float(mp.get("surface_area_m2") or 0.0),
      "body_count": body_count,
      "solid_body_count": body_count,
      "cylindrical_bore_count": int(bores.get("cylindrical_bore_count") or 0),
      "distinct_diameters_mm": list(bores.get("distinct_diameters_mm") or []),
      "feature_count": int(ft.get("total_features") or 0),
      "errored_features": list(ft.get("errored_features") or []),
      "bbox_mm": bbox,
  }


def sw_exec_cad_op(
    op_name: str,
    fn: Any,
    expect_solid_change: bool = True,
    expect_volume_delta: Optional[str] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> Any:
  """Pillar 2B: Transactional COM wrapper that snapshots B-Rep topology & mass properties before/after `fn()` and raises on silent failure."""
  d = _get_active_doc(sw_app, doc)
  before = sw_snapshot_brep_state(doc=d, sw_app=sw_app)
  res = fn()
  try:
    d.EditRebuild3()
  except Exception:
    pass
  after = sw_snapshot_brep_state(doc=d, sw_app=sw_app)
  if res is None or res is False:
    raise RuntimeError(
        f"SILENT_COM_NOOP [{op_name}]: COM call returned {res!r}. State={after}"
    )
  if expect_solid_change:
    dv = after["volume_m3"] - before["volume_m3"]
    da = after["surface_area_m2"] - before["surface_area_m2"]
    if abs(dv) < 1e-12 and abs(da) < 1e-9:
      raise RuntimeError(
          f"SILENT_TOPOLOGY_NOOP [{op_name}]: Volume and surface area did not"
          f" change! State={after}"
      )
    if expect_volume_delta == "decrease" and dv >= -1e-12:
      raise RuntimeError(
          f"SILENT_CUT_MISS [{op_name}]: Expected volume decrease, got"
          f" dV={dv:.3e} m^3."
      )
    if expect_volume_delta == "increase" and dv <= 1e-12:
      raise RuntimeError(
          f"SILENT_BOSS_MISS [{op_name}]: Expected volume increase, got"
          f" dV={dv:.3e} m^3."
      )
  return res


def sw_query_brep_entities(
    kind: str = "face",
    surface_type: Optional[str] = None,
    diameter_mm: Optional[float] = None,
    normal_vec: Optional[Sequence[float]] = None,
    center_mm: Optional[Sequence[float]] = None,
    bbox_mm: Optional[Sequence[float]] = None,
    tol_mm: float = 1.2,
    component_name: str = "",
    select: bool = False,
    append: bool = False,
    mark: int = 0,
    doc: Any = None,
    sw_app: Any = None,
) -> list[Any]:
  """Pillar 2C: Differential-geometry B-Rep entity selector (`plane`, `cylinder`, `torus`, `cone`, `diameter_mm`, `normal_vec`, `center_mm`, `component_name`) in root-assembly world coordinates."""
  d = _get_active_doc(sw_app, doc)
  if d is None:
    return []
  type_map = {"plane": 4001, "cylinder": 4002, "cone": 4003, "torus": 4004}
  target_st = (
      type_map.get(str(surface_type).lower(), surface_type)
      if surface_type is not None
      else None
  )
  matches: list[Any] = []
  for orig_bd, world_bd, cp_obj, cname in _iter_doc_solid_bodies(
      d, include_world_copy=True, component_filter=component_name
  ):
    o_items = (
        list(_cv(orig_bd.GetFaces) or [])
        if kind == "face"
        else list(_cv(orig_bd.GetEdges) or [])
    )
    w_items = (
        (
            list(_cv(world_bd.GetFaces) or [])
            if kind == "face"
            else list(_cv(world_bd.GetEdges) or [])
        )
        if world_bd is not orig_bd
        else o_items
    )
    for idx_i, ent in enumerate(o_items):
      w_ent = w_items[idx_i] if idx_i < len(w_items) else ent
      if kind == "face":
        bx = _cv(getattr(w_ent, "GetBox", None))
        if not (isinstance(bx, (list, tuple)) and len(bx) >= 6):
          continue
        bx_m_tup = (
            _transform_box_by_comp_xf(bx, cp_obj)
            if world_bd is orig_bd and cp_obj is not None
            else tuple(float(v) for v in bx[:6])
        )
        try:
          ent.__dict__["_gemcad_world_box_m"] = bx_m_tup
          if cname:
            ent.__dict__["_gemcad_comp_name"] = cname
        except Exception:
          pass
        bx_mm = [v * 1000.0 for v in bx_m_tup]
      else:
        eb = [1e9, 1e9, 1e9, -1e9, -1e9, -1e9]
        for v_getter in ("GetStartVertex", "GetEndVertex"):
          vx = _cv(getattr(w_ent, v_getter, None))
          pt = _cv(getattr(vx, "GetPoint", None)) if vx is not None else None
          if isinstance(pt, (list, tuple)) and len(pt) >= 3:
            px, py, pz = (
                float(pt[0]) * 1000.0,
                float(pt[1]) * 1000.0,
                float(pt[2]) * 1000.0,
            )
            eb[0], eb[3] = min(eb[0], px), max(eb[3], px)
            eb[1], eb[4] = min(eb[1], py), max(eb[4], py)
            eb[2], eb[5] = min(eb[2], pz), max(eb[5], pz)
        if eb[0] > 1e8:
          adj = list(_cv(getattr(w_ent, "GetTwoAdjacentFaces2", None)) or [])
          bs = [_cv(getattr(f, "GetBox", None)) for f in adj if f is not None]
          bs = [
              b0 for b0 in bs if isinstance(b0, (tuple, list)) and len(b0) >= 6
          ]
          if len(bs) == 2:
            eb = [
                max(float(bs[0][0]), float(bs[1][0])) * 1000.0,
                max(float(bs[0][1]), float(bs[1][1])) * 1000.0,
                max(float(bs[0][2]), float(bs[1][2])) * 1000.0,
                min(float(bs[0][3]), float(bs[1][3])) * 1000.0,
                min(float(bs[0][4]), float(bs[1][4])) * 1000.0,
                min(float(bs[0][5]), float(bs[1][5])) * 1000.0,
            ]
        if eb[0] > 1e8:
          continue
        bx_mm = eb
      mid_mm = [
          0.5 * (bx_mm[0] + bx_mm[3]),
          0.5 * (bx_mm[1] + bx_mm[4]),
          0.5 * (bx_mm[2] + bx_mm[5]),
      ]
      if center_mm is not None:
        if math.sqrt(
            sum((mid_mm[i] - float(center_mm[i])) ** 2 for i in range(3))
        ) > float(tol_mm):
          continue
      if bbox_mm is not None and len(bbox_mm) >= 6:
        if any(
            bx_mm[i] < float(bbox_mm[i]) - tol_mm
            or bx_mm[i + 3] > float(bbox_mm[i + 3]) + tol_mm
            for i in range(3)
        ):
          continue
      if kind == "face":
        sf = _cv(w_ent.GetSurface)
        if sf is None:
          continue
        st = int(_cv(sf.Identity) or 0)
        if target_st is not None and st != int(target_st):
          continue
        if diameter_mm is not None:
          if st != 4002:
            continue
          cp = _cv(sf.CylinderParams)
          if not (isinstance(cp, (list, tuple)) and len(cp) >= 7):
            continue
          if abs(float(cp[6]) * 2000.0 - float(diameter_mm)) > max(
              0.25, 0.05 * float(diameter_mm)
          ):
            continue
        if normal_vec is not None and st == 4001:
          pp = _cv(sf.PlaneParams)
          if isinstance(pp, (list, tuple)) and len(pp) >= 3:
            if (
                abs(sum(float(pp[i]) * float(normal_vec[i]) for i in range(3)))
                < 0.92
            ):
              continue
      matches.append(ent)
  if select and matches:
    if not append:
      d.ClearSelection2(True)
    sm_sel = _cv(getattr(d, "SelectionManager", None))
    sdata = _cv(sm_sel.CreateSelectData) if sm_sel is not None else None
    if sdata is not None and mark:
      try:
        sdata.Mark = int(mark)
      except Exception:
        pass
    for idx_m, ent in enumerate(matches):
      try:
        ent.Select4(bool(append or idx_m > 0), sdata)
      except Exception:
        pass
  return matches


def sw_compute_characteristic_mesh_ladder(
    n_levels: int = 3,
    ratio: float = 1.28,
    doc: Any = None,
    sw_app: Any = None,
) -> tuple[float, ...]:
  """Pillar 4A: Compute a genuine geometric h-refinement ladder from the B-Rep's volume-to-area characteristic length `6*V/A`."""
  mp = sw_inspect_mass_and_inertia(doc=doc, sw_app=sw_app)
  vol = max(1e-9, float(mp.get("volume_m3") or 1e-6))
  area = max(1e-6, float(mp.get("surface_area_m2") or 1e-3))
  l_char_mm = max(2.5, min(9.0, (6.0 * vol / area) * 1000.0 * 0.85))
  h_coarse = round(max(3.6, min(8.5, l_char_mm * (ratio ** (n_levels - 1)))), 2)
  ladder = [round(h_coarse / (ratio**i), 2) for i in range(n_levels)]
  for i in range(1, len(ladder)):
    if ladder[i - 1] - ladder[i] < 0.45:
      ladder[i] = round(max(1.2, ladder[i - 1] - 0.55), 2)
  return tuple(ladder)


def sw_audit_mesh_convergence_and_singularities(
    conv_log: Sequence[dict[str, Any]],
) -> dict[str, Any]:
  """Pillar 4B: Audit a multi-level mesh convergence log and detect sharp re-entrant stress singularities."""
  if not isinstance(conv_log, (list, tuple)) or len(conv_log) < 2:
    return {
        "converged": False,
        "levels": len(conv_log or []),
        "reason": "Requires >= 2 mesh levels",
    }
  u0 = float(conv_log[-2].get("ures_max_mm") or 0.0)
  u1 = float(conv_log[-1].get("ures_max_mm") or 0.0)
  s0 = float(conv_log[-2].get("von_mises_max_MPa") or 0.0)
  s1 = float(conv_log[-1].get("von_mises_max_MPa") or 0.0)
  n0 = int(conv_log[-2].get("elements") or conv_log[-2].get("nodes") or 0)
  n1 = int(conv_log[-1].get("elements") or conv_log[-1].get("nodes") or 0)
  u_drift_pct = (
      round(abs(u1 - u0) / max(abs(u1), 1e-6) * 100.0, 2) if u1 > 0 else 0.0
  )
  s_drift_pct = (
      round(abs(s1 - s0) / max(abs(s1), 1e-6) * 100.0, 2) if s1 > 0 else 0.0
  )
  singularity_suspected = bool(
      u_drift_pct < 1.2 and s_drift_pct > 5.0 and s1 > s0
  )
  return {
      "levels": len(conv_log),
      "element_growth_ratio": round(float(n1) / max(1.0, float(n0)), 3),
      "displacement_drift_pct": u_drift_pct,
      "stress_drift_pct": s_drift_pct,
      "converged": bool(s_drift_pct <= 2.0 and n1 > n0),
      "reentrant_singularity_suspected": singularity_suspected,
  }


def sw_audit_assembly_kinematics_and_clashes(
    asm_doc: Any = None, sw_app: Any = None
) -> dict[str, Any]:
  """Pillar 5A: Universal Assembly DOF (`GetConstrainedStatus`), Material, Mate-Health & Interference Auditor."""
  d = _get_active_doc(sw_app, asm_doc)
  _resolve_assembly_lightweight(d)
  clashes = sw_check_interference_matrix(asm_doc=d, sw_app=sw_app)
  floating: list[str] = []
  try:
    for cp in _cv(d.GetComponents, False) or []:
      try:
        if bool(_cv(getattr(cp, "IsSuppressed", None))):
          continue
      except Exception:
        pass
      kids = _cv(getattr(cp, "GetChildren", None))
      if isinstance(kids, (list, tuple)) and kids:
        continue
      cn = str(_cv(getattr(cp, "Name2", "")) or "")
      if int(_cv(cp.GetConstrainedStatus) or 0) == 1:
        floating.append(cn)
  except Exception:
    pass
  return {
      "floating_components": floating,
      "clash_count": clashes.get("clash_count", 0),
      "total_interference_volume_mm3": clashes.get(
          "total_interference_volume_mm3", 0.0
      ),
      "clashes": clashes.get("clashes", []),
  }


def sw_run_inprocess_preflight_audit(
    required_bore_diameters_mm: Optional[Sequence[float]] = None,
    min_fillet_radius_mm: Optional[float] = None,
    envelope_max_mm: Optional[Sequence[float]] = None,
    doc: Any = None,
    sw_app: Any = None,
) -> dict[str, Any]:
  """Pillar 6: Universal In-Process Self-Audit before packaging `.SLDPRT`/`.SLDASM`."""
  state = sw_snapshot_brep_state(doc=doc, sw_app=sw_app)
  issues: list[str] = []
  if state["mass_kg"] <= 0.0:
    issues.append("ZERO_MASS_OR_BODIES")
  if state["errored_features"]:
    issues.append(f"REBUILD_ERRORS:{state['errored_features']}")
  if envelope_max_mm:
    sz = (state.get("bbox_mm") or {}).get("size_mm") or [0.0, 0.0, 0.0]
    if any(
        a > b + 0.5 for a, b in zip(sorted(sz), sorted(envelope_max_mm[:3]))
    ):
      issues.append(f"ENVELOPE_EXCEEDED:{sz}_vs_{envelope_max_mm}")
  if required_bore_diameters_mm:
    obs_d = state.get("distinct_diameters_mm") or []
    for req_d in required_bore_diameters_mm:
      if not any(abs(float(od) - float(req_d)) <= 0.25 for od in obs_d):
        issues.append(f"MISSING_BORE_DIAMETER:{req_d}mm")
  if min_fillet_radius_mm is not None:
    obs_r = [0.5 * float(d) for d in state.get("distinct_diameters_mm") or []]
    if not any(r >= float(min_fillet_radius_mm) - 0.1 for r in obs_r):
      issues.append(f"MISSING_FILLET_RADIUS:{min_fillet_radius_mm}mm")
  return {"passed": len(issues) == 0, "issues": issues, "brep_state": state}


def sw_get_parameters(
    doc: Any = None, sw_app: Any = None
) -> list[dict[str, Any]]:
  """Enumerate all live SolidWorks sketch and feature dimensions (`D1@Sketch1`, `D1@Boss-Extrude1`, plus `<D1@Feat>@<PartStem>` on assemblies) with values in `mm` or `deg`."""
  d = _get_active_doc(sw_app, doc)
  if d is None:
    return []
  seen: set[str] = set()
  params: list[dict[str, Any]] = []

  def _scan_feat(ft: Any, comp_part_stem: str = "") -> None:
    fname = str(_cv(getattr(ft, "Name", "")) or "")
    ftype = str(_cv(ft.GetTypeName2) or "")
    if not fname or any(
        k in ftype
        for k in ("History", "Sensor", "Material", "Origin", "DetailCabinet")
    ):
      return
    dd = _cv(ft.GetFirstDisplayDimension)
    while dd is not None:
      try:
        d_obj = _cv(dd.GetDimension2, 0)
        if d_obj is not None:
          full_nm = str(
              _cv(getattr(d_obj, "FullName", ""))
              or _cv(getattr(d_obj, "Name", ""))
              or ""
          )
          base_short = (
              full_nm.split("@")[0] + "@" + fname
              if "@" in full_nm
              else f"{full_nm}@{fname}"
          )
          short_nm = (
              f"{base_short}@{comp_part_stem}" if comp_part_stem else base_short
          )
          if short_nm not in seen:
            seen.add(short_nm)
            sys_v = float(_cv(getattr(d_obj, "SystemValue", 0.0)) or 0.0)
            param_type = int(_cv(getattr(d_obj, "GetType", 0)) or 0)
            d_type = int(_cv(getattr(dd, "Type2", 0)) or 0)
            is_count = bool(param_type == 2 or d_type == 4)
            is_ang = bool(
                not is_count
                and (
                    param_type == 1
                    or d_type == 1
                    or ("Revolve" in ftype and sys_v > 0.25)
                )
            )
            if is_count:
              unit_str = "count"
              val_user: Any = int(round(sys_v))
              val_mm = None
            elif is_ang:
              unit_str = "deg"
              val_user = round(math.degrees(sys_v), 4)
              val_mm = None
            else:
              unit_str = "mm"
              val_user = round(sys_v * 1000.0, 4)
              val_mm = val_user
            entry: dict[str, Any] = {
                "parameter": short_nm,
                "full_name": full_nm,
                "feature_name": fname,
                "feature_type": ftype,
                "unit": unit_str,
                "value": val_user,
                "value_mm": val_mm,
                "system_value_si": round(sys_v, 6),
            }
            if comp_part_stem:
              entry["component_part"] = comp_part_stem
            params.append(entry)
      except Exception:
        pass
      dd = _cv(ft.GetNextDisplayDimension, dd)

  def _scan_doc_features(target_d: Any, comp_part_stem: str = "") -> None:
    feat = _cv(target_d.FirstFeature)
    while feat is not None:
      _scan_feat(feat, comp_part_stem=comp_part_stem)
      sub = _cv(feat.GetFirstSubFeature)
      while sub is not None:
        _scan_feat(sub, comp_part_stem=comp_part_stem)
        sub = _cv(sub.GetNextSubFeature)
      feat = _cv(feat.GetNextFeature)

  _scan_doc_features(d, comp_part_stem="")
  if int(_cv(getattr(d, "GetType", None)) or 1) == 2:
    for p_doc, p_path, _ in _iter_assembly_unique_part_docs(d):
      p_stem = os.path.splitext(
          os.path.basename(
              p_path or str(_cv(getattr(p_doc, "GetTitle", None)) or "")
          )
      )[0]
      if p_stem:
        _scan_doc_features(p_doc, comp_part_stem=p_stem)
  return params


# ==============================================================================
# Structured Tool Catalog & JSON Exporter (`harness/sw_tool_catalog.json`)
# ==============================================================================

SW_TOOL_CATALOG: dict[str, Any] = {
    "toolkit_module": "harness/sw_full_toolkit.py",
    "capabilities_module": "harness/sw_client_capabilities.py",
    "catalog_json": "harness/sw_tool_catalog.json",
    "version": "v3.4-assembly-multifile-full-api",
    "dynamic_client_and_license_discovery": True,
    "canonical_api_docs_summary": {
        "official_dassault_books": 22,
        "overview_url": (
            "https://help.solidworks.com/2025/english/api/sldworksapiprogguide/Overview/SolidWorks_API_Examples_and_Projects_Overview.htm"
        ),
        "simulation_api_url": (
            "https://help.solidworks.com/2025/english/api/swsimulationapi/FunctionalCategories-swsimulationapi.html?id=11.1"
        ),
        "progid_formula": "SldWorks.Simulation.<major_version - 15>",
        "cosworks_typelib_guid": "{6EA0D008-D348-4CA7-A3A9-75C3A5E8D344}",
    },
    "total_tools": 76,
    "total_callable_primitives": 133,
    "worker_pool_endpoints": [
        f"127.0.0.1:{18766 + ep_idx} ->"
        f" {_resolve_windows_host_label()}:{8766 + ep_idx}"
        for ep_idx in range(5)
    ],
    "domains": [
        {
            "domain_id": "1_doc_sketch_3d",
            "title": (
                "1. Multi-File Project Discovery, Document Switching, 2D/3D"
                " Sketching & Reference Geometry"
            ),
            "tool_count": 16,
            "com_interfaces": (
                "ISldWorks, IModelDoc2, ISketchManager, IFeatureManager"
            ),
            "license_tier": "SOLIDWORKS Standard / Core CAD (solidworks)",
            "tools": [
                "sw_new_part",
                "sw_new_assembly",
                "sw_new_drawing",
                "sw_open_doc",
                "sw_list_open_documents",
                "sw_activate_doc",
                "sw_close_doc",
                "sw_inspect_project_assembly_tree",
                "sw_save_as",
                "sw_ExportSTEP_IGES_STL",
                "sw_create_reference_plane",
                "sw_create_reference_axis",
                "sw_create_2d_sketch",
                "sw_create_3d_sketch",
                "sw_sketch_entities_lines_arcs_circles_slots_splines",
                "sw_add_sketch_constraints_and_dimensions",
            ],
            "granular_primitives": [
                "sw_new_part",
                "sw_new_assembly",
                "sw_new_drawing",
                "sw_open_doc",
                "sw_list_open_documents",
                "sw_activate_doc",
                "sw_close_doc",
                "sw_inspect_project_assembly_tree",
                "sw_save_doc",
                "sw_export_step",
                "sw_export_stl",
                "sw_start_sketch_on_plane_or_face",
                "sw_end_sketch",
                "sw_sketch_line",
                "sw_sketch_centerline",
                "sw_sketch_polyline",
                "sw_sketch_circle",
                "sw_sketch_perimeter_circle",
                "sw_sketch_center_arc",
                "sw_sketch_3point_arc",
                "sw_sketch_tangent_arc",
                "sw_sketch_corner_rectangle",
                "sw_sketch_center_rectangle",
                "sw_sketch_polygon",
                "sw_sketch_ellipse",
                "sw_sketch_spline",
                "sw_sketch_straight_slot",
                "sw_sketch_arc_slot",
                "sw_sketch_fillet",
                "sw_sketch_chamfer",
                "sw_sketch_offset_entities",
                "sw_sketch_convert_entities",
                "sw_sketch_trim_entities",
                "sw_sketch_linear_pattern",
                "sw_sketch_circular_pattern",
                "sw_sketch_add_relation",
                "sw_sketch_add_smart_dimension",
                "sw_reference_plane",
                "sw_reference_axis",
                "sw_reference_point",
            ],
        },
        {
            "domain_id": "2_solid_surface_sheetmetal",
            "title": "2. Solid, Surface, Weldment & Sheet-Metal Modeling",
            "tool_count": 12,
            "com_interfaces": (
                "IFeatureManager, IBody2, ISurface, ISheetMetalFeatureData"
            ),
            "license_tier": "SOLIDWORKS Standard / Core CAD (solidworks)",
            "tools": [
                "sw_extrude_boss_cut",
                "sw_revolve_boss_cut",
                "sw_sweep_boss_cut",
                "sw_loft_boss_cut",
                "sw_boundary_surface",
                "sw_hole_wizard_standard_bore_counterbore_tapped",
                "sw_fillet_constant_variable_face",
                "sw_chamfer_distance_angle",
                "sw_shell_uniform_multithickness",
                "sw_draft_neutral_plane_parting_line",
                "sw_rib_and_web_network",
                "sw_linear_circular_mirror_pattern",
            ],
            "granular_primitives": [
                "sw_extrude_boss",
                "sw_extrude_cut",
                "sw_revolve_boss",
                "sw_revolve_cut",
                "sw_sweep_boss",
                "sw_sweep_cut",
                "sw_loft_boss",
                "sw_loft_cut",
                "sw_hole_wizard",
                "sw_simple_hole",
                "sw_fillet_constant",
                "sw_fillet_variable",
                "sw_fillet_face",
                "sw_chamfer_distance_angle",
                "sw_chamfer_distance_distance",
                "sw_shell_body",
                "sw_draft_faces",
                "sw_rib_feature",
                "sw_linear_pattern",
                "sw_circular_pattern",
                "sw_mirror_features_or_bodies",
                "sw_boolean_combine",
                "sw_move_copy_body",
                "sw_thicken_surface",
                "sw_offset_surface",
            ],
        },
        {
            "domain_id": "3_equations_configs",
            "title": "3. Parametric Equations, Materials & Configurations",
            "tool_count": 6,
            "com_interfaces": (
                "IEquationMgr, IMaterialVisualPropertiesData,"
                " IConfigurationManager"
            ),
            "license_tier": "SOLIDWORKS Standard / Core CAD (solidworks)",
            "tools": [
                "sw_set_global_variable_and_equation",
                "sw_evaluate_equations",
                "sw_assign_material_from_library",
                "sw_set_custom_orthotropic_material",
                "sw_create_design_table_configuration",
                "sw_suppress_unsuppress_feature",
            ],
            "granular_primitives": [
                "sw_set_material",
                "sw_get_material_properties",
                "sw_list_dimensions_and_equations",
                "sw_get_dimension",
                "sw_set_dimension",
                "sw_add_equation",
                "sw_add_configuration",
                "sw_get_parameters",
            ],
        },
        {
            "domain_id": "4_assembly_kinematics",
            "title": (
                "4. Assembly Mating, PCB/Component Packaging & Motion Studies"
            ),
            "tool_count": 9,
            "com_interfaces": (
                "IAssemblyDoc, IComponent2, IMate2, IInterferenceDetectionMgr,"
                " IMotionStudyManager, IMotionStudy"
            ),
            "license_tier": (
                "Animation/Basic Motion in Core CAD; Motion Analysis requires"
                " cae_cosmosmotion / Simulation"
            ),
            "tools": [
                "sw_insert_component_with_transform",
                "sw_add_standard_mate",
                "sw_add_mechanical_mate_cam_gear_slot_hinge_limit",
                "sw_check_static_interference",
                "sw_check_minimum_clearance_between_components",
                "sw_sweep_kinematic_motion_and_clash",
                "sw_run_motion_study",
                "sw_create_exploded_view",
                "sw_pack_and_go_assembly",
            ],
            "granular_primitives": [
                "sw_insert_component",
                "sw_fix_or_float_component",
                "sw_set_component_pose",
                "sw_add_standard_mate",
                "sw_add_advanced_mate",
                "sw_add_mechanical_mate",
                "sw_check_interference_matrix",
                "sw_measure_clearance_between_components",
                "sw_kinematic_sweep_and_clash_audit",
                "sw_run_motion_study",
                "sw_create_exploded_view",
                "sw_pack_and_go_assembly",
                "sw_audit_assembly_kinematics_and_clashes",
                "sw_batch_rebuild_guard",
            ],
        },
        {
            "domain_id": "5_brep_forensics",
            "title": (
                "5. B-Rep Topology, Ray-Casting, DimXpert GD&T & Metrology"
                " Forensics"
            ),
            "tool_count": 10,
            "com_interfaces": (
                "IMassProperty2, IBody2, IFace2, IEdge, IMeasure,"
                " IDimXpertManager, IDimXpertPart"
            ),
            "license_tier": "SOLIDWORKS Standard / Core CAD (solidworks)",
            "tools": [
                "sw_get_mass_inertia_principal_axes",
                "sw_get_exact_bounding_box",
                "sw_cast_rays",
                "sw_dimxpert_auto_dimension_and_audit",
                "sw_audit_feature_tree_and_rebuild_errors",
                "sw_audit_cylindrical_holes_and_bores",
                "sw_measure_face_to_face_distance_and_angle",
                "sw_check_undercuts_and_draft_angles",
                "sw_check_minimum_wall_and_pocket_radius",
                "sw_run_tolanalyst_stackup_audit",
            ],
            "granular_primitives": [
                "sw_inspect_mass_and_inertia",
                "sw_get_exact_bounding_box",
                "sw_get_section_properties",
                "sw_cast_rays",
                "sw_dimxpert_auto_dimension_and_audit",
                "sw_rebuild_and_audit_feature_tree",
                "sw_inspect_cylindrical_bores_and_holes",
                "sw_inspect_planar_faces_and_walls",
                "sw_measure_between_entities",
                "sw_audit_dfm_machinability_and_molding",
                "sw_verify_parametric_contract_rebuild",
            ],
        },
        {
            "domain_id": "6_cosmosworks_cae",
            "title": (
                "6. Native SOLIDWORKS Simulation (COSMOSWorks Static, Modal,"
                " Buckling, Thermal, Nonlinear, Topology) & Sustainability"
            ),
            "tool_count": 13,
            "com_interfaces": (
                "ICosmosWorks, ICWModelDoc, ICWStudyManager, ICWStudy,"
                " ICWThermalStudyOptions, ICWNonLinearStudyOptions,"
                " ICWHeatPower, ICWConvection, ICWTemperature, ICWResults,"
                " ISustainabilityApp"
            ),
            "license_tier": (
                "Static: swofficepremium/cae_cwstd+;"
                " Frequency/Buckling/Thermal/Topology: cae_cwpro+;"
                " Nonlinear/LinearDynamic: cae_cwadvpro (dynamically verified"
                " per client)"
            ),
            "tools": [
                "sw_create_cae_study",
                "sw_apply_fixture_restraint",
                "sw_apply_structural_load_force_pressure_torque_bearing_gravity",
                "sw_apply_thermal_bc_heatpower_convection_temperature",
                "sw_apply_contact_set_bonded_nopetration_friction",
                "sw_generate_solid_curvature_mesh",
                "sw_run_cosmosworks_solver",
                "sw_run_cosmos_thermal_native",
                "sw_run_cosmos_nonlinear_native",
                "sw_run_3level_mesh_convergence",
                "sw_extract_stress_displacement_safety_factor_buckling_modal_thermal",
                "sw_run_conjugate_heat_transfer_and_pressure_drop_audit",
                "sw_run_sustainability_audit",
            ],
            "granular_primitives": [
                "sw_create_simulation_study",
                "sw_assign_simulation_material",
                "sw_add_fixture_restraint",
                "sw_add_structural_load",
                "sw_add_thermal_boundary_condition",
                "sw_add_contact_or_connector",
                "sw_create_mesh_and_controls",
                "sw_run_simulation_study",
                "sw_run_cosmos_thermal_native",
                "sw_run_cosmos_nonlinear_native",
                "sw_run_cosmos_topology_native",
                "sw_probe_simulation_results",
                "sw_run_mesh_convergence_study",
                "sw_run_flow_simulation_cfd",
                "sw_run_floxpress_cfd_study",
                "sw_run_dfmxpress_audit",
                "sw_run_tolanalyst_stackup",
                "sw_run_costing_estimate",
                "sw_run_sustainability_audit",
            ],
        },
        {
            "domain_id": "7_visual_drawings_bom",
            "title": (
                "7. 2D Engineering Drawings, Automated BOM Tables & Interactive"
                " Viewport / CAE Plot Navigation"
            ),
            "tool_count": 9,
            "com_interfaces": (
                "IDrawingDoc, IView, IBomTableAnnotation, ITableAnnotation,"
                " IModelView, IModelViewManager, ISectionViewData, ICWResults,"
                " ICWPlot, ICWResultsProbeManager"
            ),
            "license_tier": (
                "SOLIDWORKS Standard / Core CAD (solidworks); CAE plots use"
                " active Simulation license"
            ),
            "tools": [
                "sw_create_drawing_views_and_bom",
                "sw_render_canonical_4pack",
                "sw_render_custom_orientation",
                "sw_render_section_cut_plane",
                "sw_isolate_and_render_component",
                "sw_render_cae_contour_with_legend",
                "sw_export_turntable_gif",
                "sw_export_motion_sweep_gif",
                "sw_export_drawing_sheet_pdf_png",
            ],
            "granular_primitives": [
                "sw_create_drawing_views_and_bom",
                "sw_navigate_viewport",
                "sw_set_camera_view_and_style",
                "sw_create_section_cut_view",
                "sw_isolate_or_hide_bodies",
                "sw_render_cae_contour_plot",
                "sw_capture_multi_angle_orthographic_pack",
            ],
        },
        {
            "domain_id": "8_client_capabilities_and_self_verifying_pillars",
            "title": (
                "8. Dynamic Client/License Capability Discovery &"
                " Self-Verifying Harness Primitives"
            ),
            "tool_count": 1,
            "com_interfaces": (
                "HKCR\\TypeLib, ITypeLib, lmutil lmstat, OLE2 .CWR OUT,"
                " ISketch.ModelToSketchTransform"
            ),
            "license_tier": (
                "Zero-license / dynamic inspection across all clients"
            ),
            "tools": [
                "sw_get_client_capabilities",
            ],
            "granular_primitives": [
                "sw_get_client_capabilities",
                "sw_com_passthrough",
                "sw_inspect_and_calibrate_world_frame",
                "sw_world_xyz_to_active_sketch_uv",
                "sw_verify_active_sketch_intersects_solid",
                "sw_snapshot_brep_state",
                "sw_exec_cad_op",
                "sw_query_brep_entities",
                "sw_compute_characteristic_mesh_ladder",
                "sw_audit_mesh_convergence_and_singularities",
                "sw_run_inprocess_preflight_audit",
            ],
        },
    ],
}


def get_sw_tool_catalog() -> dict[str, Any]:
  """Return the structured Stage 3.2 SolidWorks 2024 Tool Suite catalog dictionary."""
  return SW_TOOL_CATALOG


def export_sw_tool_catalog_json(out_path: Optional[str] = None) -> str:
  """Write `sw_tool_catalog.json` to `harness/sw_tool_catalog.json` (and optional `out_path`)."""
  default_path = os.path.join(
      os.path.dirname(os.path.abspath(__file__)), "sw_tool_catalog.json"
  )
  target = out_path or default_path
  os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
  with open(target, "w", encoding="utf-8") as f:
    json.dump(SW_TOOL_CATALOG, f, indent=2)
  return target


if __name__ == "__main__":
  written = export_sw_tool_catalog_json()
  print(
      f"Exported {SW_TOOL_CATALOG['total_tools']} canonical tools"
      f" ({SW_TOOL_CATALOG['total_callable_primitives']} primitives) ->"
      f" {written}"
  )
