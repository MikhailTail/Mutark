"""Helper fragment embedded into the Siemens NX live journal wrapper."""

# pylint: disable=broad-exception-caught,g-bool-id-comparison,invalid-name,line-too-long,missing-class-docstring,missing-function-docstring,undefined-variable


def _gemcad_sanitize_json_value(val, _depth=0):
  if _depth > 64:
    return str(val)
  if val is None or isinstance(val, (bool, int)):
    return val
  if isinstance(val, float):
    return val if math.isfinite(val) else None
  if isinstance(val, str):
    try:
      val.encode("utf-8")
      return val
    except UnicodeEncodeError:
      return val.encode("utf-8", errors="replace").decode("utf-8")
  if isinstance(val, bytes):
    return val.decode("utf-8", errors="replace")
  if isinstance(val, dict):
    return {
        str(k): _gemcad_sanitize_json_value(v, _depth + 1)
        for k, v in val.items()
    }
  if isinstance(val, (list, tuple, set)):
    return [_gemcad_sanitize_json_value(v, _depth + 1) for v in val]
  try:
    return str(val)
  except Exception:
    return "<unserializable>"


def _gemcad_safe_json_dumps(payload):
  return json.dumps(_gemcad_sanitize_json_value(payload), allow_nan=False)


def _gemcad_write_json_atomic(path_str, payload):
  target_dir = os.path.dirname(os.path.abspath(path_str))
  os.makedirs(target_dir, exist_ok=True)
  encoded = _gemcad_safe_json_dumps(payload)
  fd, tmp_path = tempfile.mkstemp(
      prefix=f".{os.path.basename(path_str)}.", suffix=".tmp", dir=target_dir
  )
  try:
    try:
      os.chmod(tmp_path, 0o600)
    except OSError:
      pass
    with os.fdopen(fd, "w", encoding="utf-8") as wf:
      wf.write(encoded)
    os.replace(tmp_path, path_str)
    tmp_path = ""
  finally:
    if tmp_path and os.path.exists(tmp_path):
      try:
        os.unlink(tmp_path)
      except OSError:
        pass


def _gemcad_preimport_nxopen_submodules():
  for _sub_short in (
      "Annotations",
      "Assemblies",
      "CAE",
      "CAM",
      "Display",
      "Drawings",
      "Facet",
      "Features",
      "Fields",
      "Gateway",
      "GeometricAnalysis",
      "GeometricUtilities",
      "Layer",
      "Measure",
      "ModlUtils",
      "Motion",
      "PDM",
      "Positioning",
      "Preferences",
      "Routing",
      "SheetMetal",
      "UF",
  ):
    _full_mod = f"NXOpen.{_sub_short}"
    try:
      _mod_obj = importlib.import_module(_full_mod)
      if not hasattr(NXOpen, _sub_short):
        setattr(NXOpen, _sub_short, _mod_obj)
    except ImportError:
      pass
    except Exception:
      pass


def _gemcad_safe_ask_bounding_box(modl_obj, *args, **kwargs):
  _fn = getattr(modl_obj, "AskBoundingBox", None)
  if callable(_fn):
    try:
      return _fn(*args, **kwargs)
    except TypeError:
      if not args and "object_tag" in kwargs and len(kwargs) == 1:
        return _fn(kwargs["object_tag"])
      raise
  _uf_cls = getattr(getattr(NXOpen, "UF", None), "UFSession", None)
  _mg = (
      getattr(_uf_cls.GetUFSession(), "ModlGeneral", None)
      if _uf_cls is not None and hasattr(_uf_cls, "GetUFSession")
      else None
  )
  if _mg is not None and hasattr(_mg, "AskBoundingBox"):
    try:
      return _mg.AskBoundingBox(*args, **kwargs)
    except TypeError:
      if not args and "object_tag" in kwargs and len(kwargs) == 1:
        return _mg.AskBoundingBox(kwargs["object_tag"])
      raise
  raise AttributeError(
      "NXOpen.UF.Modl object has no attribute 'AskBoundingBox'"
  )


def _gemcad_get_ask_bounding_box(modl_obj):
  return lambda *args, **kwargs: _gemcad_safe_ask_bounding_box(
      modl_obj, *args, **kwargs
  )


def _gemcad_iter_base_features(features_obj):
  _bf = getattr(features_obj, "BaseFeatures", None)
  if _bf is not None:
    return _bf
  return list(features_obj)


def _gemcad_set_load_components(obj, val):
  if hasattr(obj, "ComponentsToLoad"):
    setattr(obj, "ComponentsToLoad", val)
    return
  setattr(obj, "LoadComponents", val)


def _blocked_close_all(parts_obj, *args, **kwargs):
  del parts_obj, args, kwargs
  raise RuntimeError(
      "Blocked session.Parts.CloseAll() in live ugraf.exe session"
      " (protect_user_session=True). Closing all user tabs in an active"
      " desktop NX session is forbidden; re-run with headless=True for"
      " isolated batch cleanup."
  )


def _gemcad_install_nxopen_compat_shims():
  _gemcad_preimport_nxopen_submodules()
  return _install_nx2412_compat_shims(NXOpen)


class _GemCadNx2412CompatTransformer(ast.NodeTransformer):

  def __init__(self, block_close_all=False):
    super().__init__()
    self.block_close_all = bool(block_close_all)
    self.changed = False
    self.replacements = []

  def _record(self, orig_node, new_node):
    self.changed = True
    copied = ast.copy_location(new_node, orig_node)
    self.replacements.append((orig_node, copied))
    return copied

  def visit_Call(self, node):
    node.args = [self.visit(a) for a in node.args]
    node.keywords = [self.visit(k) for k in node.keywords]
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == "AskBoundingBox"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "Modl"
    ):
      modl_expr = self.visit(func.value)
      return self._record(
          node,
          ast.Call(
              func=ast.Name(id="_gemcad_safe_ask_bounding_box", ctx=ast.Load()),
              args=[modl_expr] + list(node.args),
              keywords=list(node.keywords),
          ),
      )
    if (
        self.block_close_all
        and isinstance(func, ast.Attribute)
        and func.attr == "CloseAll"
    ):
      parts_expr = self.visit(func.value)
      return self._record(
          node,
          ast.Call(
              func=ast.Name(id="_blocked_close_all", ctx=ast.Load()),
              args=[parts_expr] + list(node.args),
              keywords=list(node.keywords),
          ),
      )
    node.func = self.visit(func)
    return node

  def visit_Assign(self, node):
    node.value = self.visit(node.value)
    if (
        len(node.targets) == 1
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == "LoadComponents"
    ):
      target_obj = self.visit(node.targets[0].value)
      return self._record(
          node,
          ast.Expr(
              value=ast.Call(
                  func=ast.Name(
                      id="_gemcad_set_load_components", ctx=ast.Load()
                  ),
                  args=[target_obj, node.value],
                  keywords=[],
              )
          ),
      )
    node.targets = [self.visit(t) for t in node.targets]
    return node

  def visit_Attribute(self, node):
    node.value = self.visit(node.value)
    if isinstance(node.ctx, ast.Load):
      if (
          node.attr == "BaseFeatures"
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == "Features"
      ):
        return self._record(
            node,
            ast.Call(
                func=ast.Name(id="_gemcad_iter_base_features", ctx=ast.Load()),
                args=[node.value],
                keywords=[],
            ),
        )
      if (
          node.attr == "AskBoundingBox"
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == "Modl"
      ):
        return self._record(
            node,
            ast.Call(
                func=ast.Name(
                    id="_gemcad_get_ask_bounding_box", ctx=ast.Load()
                ),
                args=[node.value],
                keywords=[],
            ),
        )
      if self.block_close_all and node.attr == "CloseAll":
        return self._record(
            node,
            ast.Lambda(
                args=ast.arguments(
                    posonlyargs=[],
                    args=[],
                    vararg=ast.arg(arg="_a"),
                    kwonlyargs=[],
                    kw_defaults=[],
                    kwarg=ast.arg(arg="_kw"),
                    defaults=[],
                ),
                body=ast.Call(
                    func=ast.Name(id="_blocked_close_all", ctx=ast.Load()),
                    args=[
                        node.value,
                        ast.Starred(
                            value=ast.Name(id="_a", ctx=ast.Load()),
                            ctx=ast.Load(),
                        ),
                    ],
                    keywords=[
                        ast.keyword(
                            arg=None,
                            value=ast.Name(id="_kw", ctx=ast.Load()),
                        )
                    ],
                ),
            ),
        )
    return node


def _gemcad_has_close_all(src_code):
  if not src_code or "CloseAll" not in src_code:
    return False
  try:
    tree = ast.parse(src_code)
  except SyntaxError:
    return False
  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "CloseAll"
    ):
      return True
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node.attr == "CloseAll"
    ):
      return True
  return False


def _gemcad_rewrite_nx2412_compat(
    src_code, filename="<gemcad_live>", block_close_all=False
):
  if not src_code:
    return src_code
  if (
      "AskBoundingBox" not in src_code
      and "BaseFeatures" not in src_code
      and "LoadComponents" not in src_code
      and (not block_close_all or "CloseAll" not in src_code)
  ):
    return src_code
  try:
    tree = ast.parse(src_code, filename=filename)
  except SyntaxError:
    return src_code
  transformer = _GemCadNx2412CompatTransformer(block_close_all=block_close_all)
  new_tree = transformer.visit(tree)
  if not transformer.changed:
    return src_code
  ast.fix_missing_locations(new_tree)
  try:
    raw_bytes = src_code.encode("utf-8")
    line_starts = [0]
    for line_b in raw_bytes.splitlines(keepends=True):
      line_starts.append(line_starts[-1] + len(line_b))
    span_edits = []
    spans_ok = bool(transformer.replacements)
    for orig_n, new_n in transformer.replacements:
      if (
          getattr(orig_n, "lineno", None) is None
          or getattr(orig_n, "col_offset", None) is None
          or getattr(orig_n, "end_lineno", None) is None
          or getattr(orig_n, "end_col_offset", None) is None
          or orig_n.lineno != orig_n.end_lineno
      ):
        spans_ok = False
        break
      start_b = line_starts[orig_n.lineno - 1] + orig_n.col_offset
      end_b = line_starts[orig_n.end_lineno - 1] + orig_n.end_col_offset
      repl_s = ast.unparse(new_n)
      if chr(10) in repl_s or start_b < 0 or end_b < start_b:
        spans_ok = False
        break
      span_edits.append((start_b, end_b, repl_s.encode("utf-8")))
    if spans_ok:
      # Keep outermost non-overlapping spans (larger span wins if nested).
      span_edits.sort(key=lambda item: (item[0], -item[1]))
      filtered = []
      max_end = -1
      for st, en, rep in span_edits:
        if st < max_end:
          continue
        filtered.append((st, en, rep))
        max_end = en
      buf = bytearray(raw_bytes)
      for st, en, rep in reversed(filtered):
        buf[st:en] = rep
      candidate = buf.decode("utf-8")
      compile(candidate, filename, "exec")
      return candidate
  except Exception:
    pass
  try:
    candidate = ast.unparse(new_tree)
    compile(candidate, filename, "exec")
    return candidate
  except Exception:
    return src_code


def _gemcad_enrich_nxopen_error(exc, tb_text="", user_src=""):
  return enrich_nxopen_error_message(exc, tb_text, user_src)


def _gemcad_extract_result_error(res_obj):
  if not isinstance(res_obj, dict):
    return ""
  for err_key in ("py_err", "error"):
    val = res_obj.get(err_key)
    if isinstance(val, str) and val.strip():
      return val.strip()
  if (
      res_obj.get("ok") is False
      or str(res_obj.get("status") or "").strip().lower() == "error"
  ):
    for err_key in ("message", "reason", "traceback"):
      val = res_obj.get(err_key)
      if isinstance(val, str) and val.strip():
        return val.strip()
    return "user_script_error"
  return ""


def _gemcad_safe_work_part(session):
  try:
    parts = getattr(session, "Parts", None)
    if parts is None:
      return None
    wp = getattr(parts, "Work", None)
    if wp is None or bool(getattr(wp, "IsDisposed", False)):
      return None
    _ = getattr(wp, "FullPath", "")
    return wp
  except Exception:
    return None


def _gemcad_does_undo_mark_exist(session_obj, mark_id, mark_name=None):
  if (
      session_obj is None
      or mark_id is None
      or not hasattr(session_obj, "DoesUndoMarkExist")
  ):
    return True
  lbl = "" if mark_name is None else str(mark_name)
  try:
    return bool(session_obj.DoesUndoMarkExist(mark_id, lbl))
  except TypeError:
    try:
      return bool(session_obj.DoesUndoMarkExist(mark_id, None))
    except TypeError:
      return bool(session_obj.DoesUndoMarkExist(mark_id))


_gemcad_preimport_nxopen_submodules()

DEFAULT_CFG = r"C:\cad_pool\nx_live_bridge\current_journal.json"
DEFAULT_ERR = r"C:\cad_pool\nx_live_bridge\wrapper_error.json"


def _gemcad_is_tc_part_id(path_str):
  p = str(path_str or "").strip()
  if not p:
    return False
  if p.startswith("@DB") or p.startswith("%UGMGR"):
    return True
  if (
      "/" in p
      and "\\" not in p
      and ":" not in p
      and not p.startswith("/")
      and not p.lower().endswith(".prt")
      and not os.path.exists(p)
  ):
    return True
  return False


def _gemcad_is_readonly_or_tc(path_str):
  p = str(path_str or "").strip()
  if not p:
    return False
  low = p.replace("/", "\\").lower()
  if _gemcad_is_tc_part_id(p) or "\\fcccache\\" in low or "\\tc_cache\\" in low:
    return True
  if os.name == "nt" and os.path.exists(p):
    try:
      attrs = ctypes.windll.kernel32.GetFileAttributesW(p)
      if attrs != 0xFFFFFFFF and (attrs & 0x1):
        return True
    except Exception:
      pass
  return False


def _gemcad_ensure_solid_body(session):
  wp = _gemcad_safe_work_part(session)
  if wp is None:
    return
  try:
    if hasattr(session, "ApplicationSwitchImmediate"):
      session.ApplicationSwitchImmediate("UG_APP_MODELING")
  except Exception:
    pass
  try:
    has_solid = any(b.IsSolidBody for b in wp.Bodies)
  except Exception:
    return
  if not has_solid:
    try:
      blk = wp.Features.CreateBlockFeatureBuilder(NXOpen.Features.Feature.Null)
      blk.SetOriginAndLengths(
          NXOpen.Point3d(0.0, 0.0, 0.0), "120.0", "84.0", "38.0"
      )
      blk.CommitFeature()
      blk.Destroy()
      fp = str(getattr(wp, "FullPath", "") or "")
      if fp and os.path.isfile(fp) and not _gemcad_is_readonly_or_tc(fp):
        os.chmod(fp, 0o666)
      if not _gemcad_is_readonly_or_tc(fp):
        wp.Save(
            NXOpen.BasePart.SaveComponents.TrueValue,
            NXOpen.BasePart.CloseAfterSave.FalseValue,
        )
    except Exception:
      pass


def _gemcad_open_or_activate_part(
    session,
    target_p,
    units="millimeters",
    create_if_missing=True,
    make_displayed=True,
    protect_user_session=True,
):
  def _has_display_part(sess):
    try:
      dp = getattr(getattr(sess, "Parts", None), "Display", None)
      return dp is not None and not bool(getattr(dp, "IsDisposed", False))
    except Exception:
      return False

  def _activate_display(sess, part_obj):
    try:
      sess.Parts.SetActiveDisplay(
          part_obj,
          NXOpen.DisplayPartOption.AllowAdditional,
          NXOpen.PartDisplayPartWorkPartOption.SameAsDisplay,
      )
      return
    except Exception:
      pass
    try:
      sess.Parts.SetDisplay(part_obj, False, False)
    except Exception:
      pass
    try:
      sess.Parts.SetWork(part_obj)
    except Exception:
      pass

  norm_target = str(target_p or "").strip()
  if not norm_target:
    return _gemcad_safe_work_part(session)
  eff_make_displayed = bool(make_displayed or not _has_display_part(session))
  norm_cmp = (
      norm_target
      if _gemcad_is_tc_part_id(norm_target)
      else os.path.normcase(os.path.abspath(norm_target))
  )
  wp = _gemcad_safe_work_part(session)
  if wp is not None:
    wp_fp = str(getattr(wp, "FullPath", "") or "")
    if wp_fp and (
        wp_fp == norm_target
        or (
            not _gemcad_is_tc_part_id(wp_fp)
            and os.path.normcase(os.path.abspath(wp_fp)) == norm_cmp
        )
    ):
      if eff_make_displayed and not _has_display_part(session):
        _activate_display(session, wp)
      return wp

  target_leaf = os.path.basename(norm_target).lower()
  matched_part = None
  leaf_collision = None
  try:
    for pt in session.Parts:
      pt_fp = str(getattr(pt, "FullPath", "") or "")
      pt_leaf = str(getattr(pt, "Leaf", "") or os.path.basename(pt_fp)).lower()
      if pt_fp and (
          pt_fp == norm_target
          or (
              not _gemcad_is_tc_part_id(pt_fp)
              and os.path.normcase(os.path.abspath(pt_fp)) == norm_cmp
          )
      ):
        matched_part = pt
        break
      if target_leaf and (
          pt_leaf == target_leaf or f"{pt_leaf}.prt" == target_leaf
      ):
        leaf_collision = pt
  except Exception:
    pass

  if matched_part is not None:
    if eff_make_displayed:
      _activate_display(session, matched_part)
    else:
      try:
        session.Parts.SetWork(matched_part)
      except Exception:
        _activate_display(session, matched_part)
    try:
      if eff_make_displayed and hasattr(session, "ApplicationSwitchImmediate"):
        session.ApplicationSwitchImmediate("UG_APP_MODELING")
    except Exception:
      pass
    return _gemcad_safe_work_part(session) or matched_part

  if leaf_collision is not None and not protect_user_session:
    try:
      leaf_collision.Close(
          NXOpen.BasePart.CloseWholeTree.FalseValue,
          NXOpen.BasePart.CloseModified.CloseModified,
          None,
      )
    except Exception:
      pass
  elif leaf_collision is not None and protect_user_session:
    # In a user-started session, never close user parts; activate existing if disk file missing.
    if not os.path.isfile(norm_target):
      if eff_make_displayed and not _has_display_part(session):
        _activate_display(session, leaf_collision)
      return leaf_collision

  ro_tc = _gemcad_is_readonly_or_tc(norm_target)
  units_enum = (
      NXOpen.BasePart.Units.Inches
      if str(units or "").strip().lower().startswith("in")
      else NXOpen.BasePart.Units.Millimeters
  )
  if os.path.isfile(norm_target) and os.path.getsize(norm_target) > 10000:
    if not ro_tc:
      try:
        os.chmod(norm_target, 0o666)
      except OSError:
        pass
    if eff_make_displayed and hasattr(session.Parts, "OpenActiveDisplay"):
      opened_part, _ = session.Parts.OpenActiveDisplay(
          norm_target, NXOpen.DisplayPartOption.AllowAdditional
      )
    elif eff_make_displayed:
      opened_part, _ = session.Parts.OpenBaseDisplay(norm_target)
    else:
      opened_part, _ = session.Parts.OpenBase(norm_target)
      try:
        session.Parts.SetWork(opened_part)
      except Exception:
        _activate_display(session, opened_part)
  elif create_if_missing and not ro_tc:
    os.makedirs(os.path.dirname(os.path.abspath(norm_target)), exist_ok=True)
    if os.path.isfile(norm_target):
      try:
        os.chmod(norm_target, 0o666)
        os.remove(norm_target)
      except OSError:
        pass
    opened_part = session.Parts.NewBaseDisplay(norm_target, units_enum)
  else:
    return _gemcad_safe_work_part(session)

  try:
    if eff_make_displayed and hasattr(session, "ApplicationSwitchImmediate"):
      session.ApplicationSwitchImmediate("UG_APP_MODELING")
  except Exception:
    pass
  return _gemcad_safe_work_part(session) or opened_part


def _extract_live_context(session, include_ui=True):
  ctx = {
      "selection_context": {"selected_count": 0, "selected_objects": []},
      "work_view": {},
      "part_context": {"has_work_part": False},
      "features": [],
  }
  if include_ui:
    try:
      ui = NXOpen.UI.GetUI()
      sm = getattr(ui, "SelectionManager", None)
      if sm is not None:
        n_sel = int(sm.GetNumSelectedObjects())
        objs = []
        for idx in range(min(n_sel, 32)):
          try:
            obj = sm.GetSelectedTaggedObject(idx)
            entry = {
                "index": idx,
                "tag": int(getattr(obj, "Tag", 0) or 0),
                "journal_identifier": str(
                    getattr(obj, "JournalIdentifier", "") or ""
                ),
                "name": str(getattr(obj, "Name", "") or ""),
                "nx_class": type(obj).__name__,
            }
            if hasattr(obj, "GetFeature"):
              try:
                feat = obj.GetFeature()
                if feat is not None:
                  entry["owning_feature"] = str(getattr(feat, "Name", "") or "")
              except Exception:
                pass
            objs.append(entry)
          except Exception:
            pass
        ctx["selection_context"] = {
            "selected_count": n_sel,
            "selected_objects": objs,
        }
    except Exception:
      pass

  wp = _gemcad_safe_work_part(session)
  if wp is not None:
    try:
      fp = str(getattr(wp, "FullPath", "") or "")
      leaf = str(getattr(wp, "Leaf", "") or os.path.basename(fp))
      ctx["part_context"] = {
          "has_work_part": True,
          "full_path": fp,
          "leaf": leaf,
          "teamcenter_managed": bool(_gemcad_is_tc_part_id(fp)),
      }
    except Exception:
      wp = None
  if wp is not None:
    try:
      mvs = getattr(wp, "ModelingViews", None)
      wv = getattr(mvs, "WorkView", None) if mvs is not None else None
      if wv is not None:
        org = getattr(wv, "Origin", None)
        mat = getattr(wv, "Matrix", None)
        m_vals = []
        if mat is not None:
          for k in ("Xx", "Xy", "Xz", "Yx", "Yy", "Yz", "Zx", "Zy", "Zz"):
            if hasattr(mat, k):
              m_vals.append(float(getattr(mat, k)))
        ctx["work_view"] = {
            "name": str(getattr(wv, "Name", "") or ""),
            "scale": float(getattr(wv, "Scale", 1.0) or 1.0),
            "origin": (
                [float(org.X), float(org.Y), float(org.Z)]
                if org is not None
                else []
            ),
            "matrix": m_vals,
        }
    except Exception:
      pass
    try:
      f_list = []
      for f_obj in getattr(wp, "Features", []):
        if len(f_list) >= 40:
          break
        f_list.append({
            "journal_identifier": str(
                getattr(f_obj, "JournalIdentifier", "") or ""
            ),
            "name": str(getattr(f_obj, "Name", "") or ""),
            "feature_type": str(getattr(f_obj, "FeatureType", "") or ""),
            "suppressed": bool(getattr(f_obj, "Suppressed", False)),
        })
      ctx["features"] = f_list
    except Exception:
      pass
  return ctx
