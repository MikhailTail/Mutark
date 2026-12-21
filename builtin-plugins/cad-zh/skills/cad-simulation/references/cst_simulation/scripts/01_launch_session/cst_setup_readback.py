#!/usr/bin/env python3
"""Read canonical CST settings from a .cst archive in memory (license-free)."""

import argparse
from collections.abc import Mapping, Sequence
import importlib.util
import json
import math
import pathlib
import struct
import sys
from typing import Any
import zlib

_COMMON_KEYS = (
    "solver_family sigma_s_m dk df tan_d_freq_ghz port_type z0_ohm"
    " boundary_x boundary_z_top f_start_ghz f_stop_ghz sweep_points"
).split()
_TD_KEYS = (
    "mesh_type simplified_pba steps_per_wave min_step_xy_mm"
    " steady_state_limit_db max_pulse_widths use_arfilter arfilter_type"
    " s_para_adjustment wg_port_broadband surface_impedance_order"
).split()
_FD_KEYS = (
    "f_adapt_ghz max_delta_s max_passes order_tet mixed_order_tet"
    " matrix_solver sweep_type"
).split()
_SOLVER_KEYS: Mapping[str, list[str]] = {"cst_td": _TD_KEYS, "cst_fd": _FD_KEYS}
_FS = {"hz": 1e-9, "khz": 1e-6, "mhz": 1e-3, "ghz": 1.0, "thz": 1e3}
_LS = {"m": 1e3, "cm": 10.0, "mm": 1.0, "um": 1e-3, "mil": 0.0254, "in": 25.4}
_BOOLS = {"true": True, "1": True, "false": False, "0": False}
_FMIN, _FMAX = "minimum min fmin start".split(), "maximum max fmax stop".split()
_Z0 = "solver fdsolver port discreteport discretefaceport touchstone".split()
_PM = {"create", "portnumber", "normingimpedance", "impedance"}
_SOLV = {"changesolvertype", "changesolverandmeshtype"}
_PORT_S = (
    "port=waveguide waveguideport=waveguide"
    " discretefaceport=discrete_face discreteport=discrete"
)
_PORT_MAP = dict(p.split("=") for p in _PORT_S.split())
_NORM_S = (
    "pba=PBA hexahedral=PBA staircase=Staircase 1=First 1st=First first=First"
    " 2=Second 2nd=Second second=Second 3=Third 3rd=Third third=Third"
)
_NORM_MAP = dict(p.split("=") for p in _NORM_S.split())
_RULE_SPEC = (
    "solver=simplifiedpbamethod:b:simplified_pba,usearfilter:b:use_arfilter,"
    "sparaadjustment:b:s_para_adjustment,frequencysamples:p:sweep_points,"
    "waveguideportbroadband:b:wg_port_broadband,steadystatelimit:f:"
    "steady_state_limit_db,numberofpulsewidths:i:max_pulse_widths,"
    "surfaceimpedanceorder:i:surface_impedance_order;fdsolver="
    "setnumberofresultdatasamples:p:sweep_points,mixedordertet:b:"
    "mixed_order_tet,type:s:matrix_solver,ordertet:n:order_tet;meshsettings="
    "stepsperwavenear:f:steps_per_wave,minstepgeometryx:l:min_step_xy_mm,"
    "minstepgeometryy:l:min_step_xy_mm;meshadaption3d=maxdeltas:f:max_delta_s,"
    "maxpasses:i:max_passes;boundary=xmin:s:boundary_x,xmax:s:boundary_x,"
    "ymin:s:boundary_ymin,ymax:s:boundary_ymax,zmin:s:boundary_z_min,"
    "zmax:s:boundary_z_top;background=yminspace:l:ymin_space_mm,"
    "ymaxspace:l:ymax_space_mm;touchstone=setnsamples:p:sweep_points;"
    "mesh=meshtype:n:mesh_type;arfilter=setalgorithmtype:s:arfilter_type"
)
_SWEEP = {"fast": "Fast", "discrete": "Discrete", "general": "General purpose"}
_VBA_OBJS = ("units", "material", "meshsettings", "fdsolver")
_SCALAR_RULES: dict[tuple[str, str], tuple[str, str]] = {}
for _grp in _RULE_SPEC.split(";"):
  _obj, _items = _grp.split("=", 1)
  for _m, _k, _d in (e.split(":") for e in _items.split(",")):
    _SCALAR_RULES[(_obj, _m)] = (_k, _d)


def _load_inspector() -> Any:
  here, name = pathlib.Path(__file__), "cst_readonly_inspector.py"
  cands = (here.absolute().with_name(name), here.resolve().with_name(name))
  path = next(p for p in cands if p.is_file())
  spec = importlib.util.spec_from_file_location("cst_readonly_inspector", path)
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(mod)
  return mod


def _decode(raw: bytes) -> str:
  enc = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"
  return raw.decode(enc, errors="replace").lstrip("\ufeff")


def _parse_json(raw: bytes) -> Any:
  try:
    return json.loads(_decode(raw)) if raw else None
  except ValueError:
    return None


def _norm_solver(text: str) -> str | None:
  low = text.strip().lower()
  head = low.split("-", 1)[0]
  if "time" in low or "transient" in low or head == "t":
    return "cst_td"
  return "cst_fd" if ("freq" in low or head == "f") else None


def _to_float(val: Any, params: Mapping[str, float]) -> float | None:
  if isinstance(val, bool) or val is None:
    return None
  if isinstance(val, (int, float)):
    return float(val) if math.isfinite(val) else None
  t = str(val).strip()
  try:
    n = params[t.lower()] if t.lower() in params else float(t.rstrip("%&#!"))
    return n if math.isfinite(n) else None
  except ValueError:
    return None


def _strip_comment(line: str) -> str:
  if "'" not in line:
    return line.strip()
  in_q = False
  for i, ch in enumerate(line):
    if ch == '"':
      in_q = not in_q
    elif ch == "'" and not in_q:
      return line[:i].strip()
  return line.strip()


def _split_args(tail: str) -> list[str]:
  args, buf, in_q = [], [], False
  for ch in tail:
    if ch == '"':
      in_q = not in_q
    elif ch == "," and not in_q:
      args.append("".join(buf).strip())
      buf.clear()
    else:
      buf.append(ch)
  return args + ["".join(buf).strip()] if (buf or args) else args


def extract_canonical_settings(entries: Mapping[str, bytes]) -> dict[str, Any]:
  """Extracts canonical_settings, key_sources, and missing_keys from entries."""
  by_norm = {k.replace("\\", "/").lower(): (k, v) for k, v in entries.items()}
  out, sources, params = {}, {}, {}
  vba_member, vba_text = "", ""

  def set_val(key: str, val: Any, member: str = "") -> None:
    out[key], sources[key] = val, member or vba_member

  def set_sf(val: Any, member: str = "") -> None:
    if sf := _norm_solver(str(val or "")):
      set_val("solver_family", sf, member)

  def pop_val(key: str) -> None:
    out.pop(key, None)
    sources.pop(key, None)

  if pair := by_norm.get("model/parameters.json"):
    po = _parse_json(pair[1])
    pitems = po.get("parameters") if isinstance(po, dict) else po
    for item in pitems if isinstance(pitems, list) else ():
      raw_n = item.get("name") if isinstance(item, dict) else None
      if name := str(raw_n or "").strip():
        rv = item.get("value", item.get("expr"))
        if (num := _to_float(rv, {})) is not None:
          params[name.lower()] = num
          set_val(name, num, pair[0])
        elif rv is not None and str(rv).strip():
          set_val(name, str(rv).strip(), pair[0])
  if pair := by_norm.get("model/model.prj"):
    m, raw = pair
    if isinstance(pj := _parse_json(raw), dict):
      set_sf(pj.get("Last Solver Type") or pj.get("Last Solver Type Abb"), m)
    else:
      for ln in _decode(raw).splitlines():
        if ln.lower().startswith("last solver type:"):
          set_sf(ln[17:], m)
  if pair := by_norm.get("model/simulationproperties.json"):
    if isinstance(sim := _parse_json(pair[1]), dict):
      ro = sim.get("run_options")
      for opt in ro.values() if isinstance(ro, dict) else ():
        if isinstance(opt, dict) and opt.get("active"):
          set_sf(opt.get("active_solver"), pair[0])
      set_sf(sim.get("active_solver") or sim.get("solver"), pair[0])
      fr, u, f1, f2 = sim.get("frequency"), 1.0, None, None
      if isinstance(fr, dict):
        u = _FS.get(str(fr.get("unit", "ghz")).lower(), 1.0)
        f1 = next((fr[k] for k in _FMIN if k in fr), None)
        f2 = next((fr[k] for k in _FMAX if k in fr), None)
      elif isinstance(fr, list) and len(fr) >= 2:
        f1, f2 = fr[0], fr[1]
      for dst, rf in (("f_start_ghz", f1), ("f_stop_ghz", f2)):
        if (fv := _to_float(rf, params)) is not None:
          set_val(dst, fv * u, pair[0])
  if pair := by_norm.get("model/3d/model.mod"):
    vba_member, vba_text = pair[0], _decode(pair[1])
  if not vba_text.strip() and "model/3d/modelhistory.json" in by_norm:
    vba_member, raw_mh = by_norm["model/3d/modelhistory.json"]
    mh = _parse_json(raw_mh)
    hitems = mh.get("history") if isinstance(mh, dict) else mh
    lines = []
    for it in hitems if isinstance(hitems, list) else ():
      code = it.get("code") if isinstance(it, dict) else None
      seq = [code] if isinstance(code, str) else code
      if isinstance(seq, list):
        lines.extend(ln for ln in seq if isinstance(ln, str))
    vba_text = "\n".join(lines)
  fs, ls, stack, mat = 1.0, 1.0, [], {}

  def flush_mat() -> None:
    mtype, name = mat.get("type", "").lower(), mat.get("name", "").lower()
    skip = name.startswith("vacuum") or name in {"air_0", "pec"}
    if mtype == "lossy metal":
      if (sig := _to_float(mat.get("sigma"), params)) is not None and sig > 0:
        set_val("sigma_s_m", sig)
    elif mtype == "normal" and not skip:
      if (dk := _to_float(mat.get("epsilon"), params)) is not None:
        set_val("dk", dk)
      if _BOOLS.get(mat.get("tandgiven", "true").lower(), True):
        if (df := _to_float(mat.get("tand"), params)) is not None:
          set_val("df", df)
        if (tf := _to_float(mat.get("tandfreq"), params)) is not None:
          mfs = _FS.get(mat.get("funit", "").lower(), fs)
          set_val("tan_d_freq_ghz", tf * mfs)
        if tdm := mat.get("tandmodel"):
          set_val("tan_d_model", tdm)
    mat.clear()

  for raw_ln in vba_text.splitlines():
    if not (s := _strip_comment(raw_ln)) or s == ".":
      continue
    low = s.lower()
    if low.startswith("with "):
      stack.append(s[5:].strip().split("(", 1)[0].strip().lower())
      continue
    if low == "end with" or low.startswith("end with "):
      if stack and stack.pop() == "material" and mat:
        flush_mat()
      continue
    body = s[1:] if (dot := s.startswith(".") and bool(stack)) else s
    pts = body.split(None, 1)
    if "(" in pts[0]:
      h, r = body.split("(", 1)
      pts = [h, r.removesuffix(")")]
    obj, meth = (stack[-1], pts[0].lower()) if dot else ("", pts[0].lower())
    if not dot and "." in meth:
      obj, meth = meth.split(".", 1)
    if obj in _PORT_MAP and meth in _PM:
      set_val("port_type", _PORT_MAP[obj])
    is_z0 = obj in _Z0 and meth in {"normingimpedance", "impedance"}
    keep = is_z0 or obj in _VBA_OBJS or (obj, meth) in _SCALAR_RULES
    if not (keep or meth in _SOLV or meth == "frequencyrange"):
      continue
    args = _split_args(pts[1]) if len(pts) > 1 else []
    if obj == "meshsettings" and meth == "set" and len(args) >= 2:
      meth, args = args[0].lower(), args[1:]
    a0 = args[0] if args else ""
    if meth in _SOLV:
      set_sf(a0)
    elif is_z0 and (z0 := _to_float(a0, params)) is not None:
      set_val("z0_ohm", z0)
    elif (rule := _SCALAR_RULES.get((obj, meth))) is not None:
      knd, key = rule
      n = _to_float(a0, params) if knd in "filp" else None
      if knd == "b" and (bv := _BOOLS.get(a0.lower())) is not None:
        set_val(key, bv)
      elif knd in "fl" and n is not None:
        set_val(key, n * (ls if knd == "l" else 1.0))
      elif knd in "ip" and n is not None and n == int(n):
        if knd == "i" or n > 0:
          set_val(key, int(n))
      elif knd in "ns" and a0:
        set_val(key, _NORM_MAP.get(a0.lower(), a0) if knd == "n" else a0)
    elif obj == "units":
      if meth == "setunit" and len(args) > 1:
        meth, a0 = a0.lower(), args[1]
      fs = _FS.get(a0.lower(), fs) if meth == "frequency" else fs
      ls = _LS.get(a0.lower(), ls) if meth in {"length", "geometry"} else ls
    elif obj == "material":
      if meth == "reset":
        mat.clear()
      elif meth == "create" and mat:
        flush_mat()
      elif meth == "setmaterialunit" and a0:
        mat["funit"] = a0
      elif meth == "materialunit" and a0.lower() == "frequency" and args[1:]:
        mat["funit"] = args[1]
      elif a0:
        mat["sigma" if meth == "kappa" else meth] = a0
    elif obj == "solver" and meth == "frequencyrange" and len(args) >= 2:
      for dst, rf in (("f_start_ghz", args[0]), ("f_stop_ghz", args[1])):
        if (fv := _to_float(rf, params)) is not None:
          set_val(dst, fv * fs)
    elif obj == "fdsolver":
      if meth == "resetsampleintervals":
        if a0.lower() in {"", "all", "adaptation"}:
          pop_val("f_adapt_ghz")
        if a0.lower() in {"", "all"}:
          pop_val("sweep_points")
      elif meth == "addsampleinterval" and len(args) >= 3:
        is_a = len(args) >= 5 and bool(_BOOLS.get(args[4].lower()))
        if is_a and (fa := _to_float(args[0], params)) is not None:
          set_val("f_adapt_ghz", fa * fs)
        elif not is_a and (n := _to_float(args[2], params)) and n == int(n) > 0:
          set_val("sweep_points", int(n))
      elif meth == "setmethod" and len(args) >= 2 and (a1 := args[1]):
        st = next((v for k, v in _SWEEP.items() if k in a1.lower()), a1)
        set_val("sweep_type", st)
  sf = str(out.get("solver_family", ""))
  for fam, keys in _SOLVER_KEYS.items():
    for drop_k in () if fam == sf else keys:
      pop_val(drop_k)
  mk = [k for k in _COMMON_KEYS + _SOLVER_KEYS.get(sf, []) if k not in out]
  return {"canonical_settings": out, "key_sources": sources, "missing_keys": mk}


def read_cst_canonical_settings(cst_path: str | pathlib.Path) -> dict[str, Any]:
  """Reads a .cst archive in memory and returns canonical settings."""
  entries = _load_inspector().read_cst_archive_in_memory(str(cst_path))
  return extract_canonical_settings(entries)


def main(argv: Sequence[str] | None = None) -> int:
  """CLI: reads a .cst file and prints or writes canonical settings JSON."""
  p = argparse.ArgumentParser(description="Read canonical settings from .cst.")
  p.add_argument("cst_path", type=pathlib.Path)
  p.add_argument("--option-key", default="")
  p.add_argument("--out", dest="out_path", type=pathlib.Path)
  args = p.parse_args(argv)
  try:
    res, k = read_cst_canonical_settings(args.cst_path), args.option_key
    out_obj: dict[str, Any] = {f: {k: res[f]} for f in res} if k else res
    if args.out_path is not None:
      doc = out_obj
      if k and args.out_path.is_file():
        doc = json.loads(args.out_path.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
          raise ValueError("existing --out JSON must be an object")
        for field in res:
          bucket = doc.setdefault(field, {})
          if not isinstance(bucket, dict):
            raise ValueError(f"existing --out {field!r} must be an object")
          bucket[k] = res[field]
      args.out_path.write_text(json.dumps(doc, indent=2) + "\n", "utf-8")
  except (OSError, ValueError, struct.error, zlib.error) as err:
    print(f"ERROR: {err}", file=sys.stderr)
    return 2
  print(json.dumps(out_obj, indent=2))
  return 0


if __name__ == "__main__":
  sys.exit(main())
