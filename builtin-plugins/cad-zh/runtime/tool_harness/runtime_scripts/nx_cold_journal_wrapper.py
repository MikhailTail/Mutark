"""Cold `run_journal.exe` wrapper template rendered by `nx_pool_daemon.py`."""

# pylint: disable=broad-exception-caught,exec-used,invalid-name,missing-class-docstring,missing-function-docstring,redefined-outer-name,undefined-variable


def _gemcad_sanitize_json_value(val, _depth=0):
  if _depth > 64:
    return str(val)
  if val is None or isinstance(val, (bool, int)):
    return val
  if isinstance(val, float):
    return val if math.isfinite(val) else None
  if isinstance(val, str):
    try:
      val.encode('utf-8')
      return val
    except UnicodeEncodeError:
      return val.encode('utf-8', errors='replace').decode('utf-8')
  if isinstance(val, bytes):
    return val.decode('utf-8', errors='replace')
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
    return '<unserializable>'


def _gemcad_write_json_atomic(path_str, payload):
  target_dir = os.path.dirname(os.path.abspath(path_str))
  os.makedirs(target_dir, exist_ok=True)
  encoded = json.dumps(_gemcad_sanitize_json_value(payload), allow_nan=False)
  fd, tmp_p = tempfile.mkstemp(
      prefix=f'.{os.path.basename(path_str)}.', suffix='.tmp', dir=target_dir
  )
  try:
    try:
      os.chmod(tmp_p, 0o600)
    except OSError:
      pass
    with os.fdopen(fd, 'w', encoding='utf-8') as wf:
      wf.write(encoded)
    os.replace(tmp_p, path_str)
    tmp_p = ''
  finally:
    if tmp_p and os.path.exists(tmp_p):
      try:
        os.unlink(tmp_p)
      except OSError:
        pass


for _sub_s in (
    'Annotations',
    'Assemblies',
    'CAE',
    'CAM',
    'Display',
    'Drawings',
    'Facet',
    'Features',
    'Fields',
    'Gateway',
    'GeometricAnalysis',
    'GeometricUtilities',
    'Layer',
    'Measure',
    'ModlUtils',
    'Motion',
    'PDM',
    'Positioning',
    'Preferences',
    'Routing',
    'SheetMetal',
    'UF',
):
  try:
    _m_sub = importlib.import_module(f'NXOpen.{_sub_s}')
    if not hasattr(NXOpen, _sub_s):
      setattr(NXOpen, _sub_s, _m_sub)
  except ImportError:
    pass
  except Exception:
    pass
WORK_DIR = __GEMCAD_COLD_WORK_DIR__
ACTIVE_PART_PATH = __GEMCAD_COLD_ACTIVE_PART_PATH__
OUT_JSON = __GEMCAD_COLD_OUT_JSON__
UNDO_LABEL = __GEMCAD_COLD_UNDO_LABEL__
USER_SRC_RAW = __GEMCAD_COLD_USER_SRC_RAW__


def _gemcad_safe_wp(session):
  try:
    parts = getattr(session, 'Parts', None)
    wp = getattr(parts, 'Work', None) if parts is not None else None
    if wp is None or bool(getattr(wp, 'IsDisposed', False)):
      return None
    _ = getattr(wp, 'FullPath', '')
    return wp
  except Exception:
    return None


def _gemcad_does_undo_mark_exist(session_obj, mark_id, mark_name=None):
  if (
      session_obj is None
      or mark_id is None
      or not hasattr(session_obj, 'DoesUndoMarkExist')
  ):
    return True
  _lbl = '' if mark_name is None else str(mark_name)
  try:
    return bool(session_obj.DoesUndoMarkExist(mark_id, _lbl))
  except TypeError:
    try:
      return bool(session_obj.DoesUndoMarkExist(mark_id, None))
    except TypeError:
      return bool(session_obj.DoesUndoMarkExist(mark_id))


def _gemcad_safe_ask_bounding_box(modl_obj, *args, **kwargs):
  _fn = getattr(modl_obj, 'AskBoundingBox', None)
  if callable(_fn):
    try:
      return _fn(*args, **kwargs)
    except TypeError:
      if not args and 'object_tag' in kwargs and len(kwargs) == 1:
        return _fn(kwargs['object_tag'])
      raise
  _uf_c = getattr(getattr(NXOpen, 'UF', None), 'UFSession', None)
  _mg = (
      getattr(_uf_c.GetUFSession(), 'ModlGeneral', None)
      if _uf_c is not None and hasattr(_uf_c, 'GetUFSession')
      else None
  )
  if _mg is not None and hasattr(_mg, 'AskBoundingBox'):
    try:
      return _mg.AskBoundingBox(*args, **kwargs)
    except TypeError:
      if not args and 'object_tag' in kwargs and len(kwargs) == 1:
        return _mg.AskBoundingBox(kwargs['object_tag'])
      raise
  raise AttributeError(
      "NXOpen.UF.Modl object has no attribute 'AskBoundingBox'"
  )


def _gemcad_get_ask_bounding_box(modl_obj):
  return lambda *args, **kwargs: _gemcad_safe_ask_bounding_box(
      modl_obj, *args, **kwargs
  )


def _gemcad_iter_base_features(features_obj):
  _bf = getattr(features_obj, 'BaseFeatures', None)
  if _bf is not None:
    return _bf
  return list(features_obj)


def _gemcad_set_load_components(obj, val):
  if hasattr(obj, 'ComponentsToLoad'):
    setattr(obj, 'ComponentsToLoad', val)
    return
  setattr(obj, 'LoadComponents', val)


class _GemCadColdCompatTransformer(ast.NodeTransformer):

  def __init__(self):
    super().__init__()
    self.changed = False

  def visit_Call(self, node):
    node.args = [self.visit(a) for a in node.args]
    node.keywords = [self.visit(k) for k in node.keywords]
    func = node.func
    if (
        isinstance(func, ast.Attribute)
        and func.attr == 'AskBoundingBox'
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == 'Modl'
    ):
      modl_expr = self.visit(func.value)
      self.changed = True
      return ast.copy_location(
          ast.Call(
              func=ast.Name(id='_gemcad_safe_ask_bounding_box', ctx=ast.Load()),
              args=[modl_expr] + list(node.args),
              keywords=list(node.keywords),
          ),
          node,
      )
    node.func = self.visit(func)
    return node

  def visit_Assign(self, node):
    node.value = self.visit(node.value)
    if (
        len(node.targets) == 1
        and isinstance(node.targets[0], ast.Attribute)
        and node.targets[0].attr == 'LoadComponents'
    ):
      target_obj = self.visit(node.targets[0].value)
      self.changed = True
      return ast.copy_location(
          ast.Expr(
              value=ast.Call(
                  func=ast.Name(
                      id='_gemcad_set_load_components', ctx=ast.Load()
                  ),
                  args=[target_obj, node.value],
                  keywords=[],
              )
          ),
          node,
      )
    node.targets = [self.visit(t) for t in node.targets]
    return node

  def visit_Attribute(self, node):
    node.value = self.visit(node.value)
    if isinstance(node.ctx, ast.Load):
      if (
          node.attr == 'BaseFeatures'
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == 'Features'
      ):
        self.changed = True
        return ast.copy_location(
            ast.Call(
                func=ast.Name(id='_gemcad_iter_base_features', ctx=ast.Load()),
                args=[node.value],
                keywords=[],
            ),
            node,
        )
      if (
          node.attr == 'AskBoundingBox'
          and isinstance(node.value, ast.Attribute)
          and node.value.attr == 'Modl'
      ):
        self.changed = True
        return ast.copy_location(
            ast.Call(
                func=ast.Name(
                    id='_gemcad_get_ask_bounding_box', ctx=ast.Load()
                ),
                args=[node.value],
                keywords=[],
            ),
            node,
        )
    return node


def _gemcad_has_close_all(src_txt):
  if not src_txt or 'CloseAll' not in src_txt:
    return False
  try:
    tree = ast.parse(src_txt)
  except SyntaxError:
    return False
  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == 'CloseAll'
    ):
      return True
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.ctx, ast.Load)
        and node.attr == 'CloseAll'
    ):
      return True
  return False


def _gemcad_rewrite_compat(src_txt):
  if not src_txt or (
      'AskBoundingBox' not in src_txt
      and 'BaseFeatures' not in src_txt
      and 'LoadComponents' not in src_txt
  ):
    return src_txt
  try:
    tree = ast.parse(src_txt, filename='<nxopen_journal>')
  except SyntaxError:
    return src_txt
  tr = _GemCadColdCompatTransformer()
  new_tree = tr.visit(tree)
  if not tr.changed:
    return src_txt
  ast.fix_missing_locations(new_tree)
  try:
    cand = ast.unparse(new_tree)
    compile(cand, '<nxopen_journal>', 'exec')
    return cand
  except Exception:
    return src_txt


def _gemcad_install_shims():
  return _install_nx2412_compat_shims(NXOpen)


def _gemcad_enrich_err(exc, tb_txt, src_txt):
  return enrich_nxopen_error_message(exc, tb_txt, src_txt)


def _gemcad_ensure_solid_body(session):
  wp = _gemcad_safe_wp(session)
  if wp is None:
    return
  try:
    if hasattr(session, 'ApplicationSwitchImmediate'):
      session.ApplicationSwitchImmediate('UG_APP_MODELING')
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
          NXOpen.Point3d(0.0, 0.0, 0.0), '120.0', '84.0', '38.0'
      )
      blk.CommitFeature()
      blk.Destroy()
      fp = getattr(wp, 'FullPath', '')
      if fp and os.path.isfile(fp):
        os.chmod(fp, 0o666)
      wp.Save(
          NXOpen.BasePart.SaveComponents.TrueValue,
          NXOpen.BasePart.CloseAfterSave.FalseValue,
      )
    except Exception:
      pass


def _gemcad_run():
  _uf_compat = _gemcad_install_shims()
  session = NXOpen.Session.GetSession()
  user_src = USER_SRC_RAW
  _has_close_all = _gemcad_has_close_all(user_src)
  if not _has_close_all:
    try:
      if hasattr(session, 'ApplicationSwitchImmediate'):
        session.ApplicationSwitchImmediate('UG_APP_MODELING')
    except Exception:
      pass
  _undo_mark = None
  if not _has_close_all:
    try:
      if hasattr(NXOpen.Session, 'MarkVisibility'):
        _undo_mark = session.SetUndoMark(
            NXOpen.Session.MarkVisibility.Visible, UNDO_LABEL
        )
    except Exception:
      _undo_mark = None
  user_src = _gemcad_rewrite_compat(user_src)

  def _gemcad_is_readonly_or_tc(path_str):
    p = str(path_str or '').strip()
    if not p:
      return False
    low = p.replace('/', '\\').lower()
    if (
        p.upper().startswith(('@DB', '%UGMGR'))
        or '\\fcccache\\' in low
        or '\\tc_cache\\' in low
    ):
      return True
    if (
        '/' in p
        and '\\' not in p
        and ':' not in p
        and not p.startswith('/')
        and not p.lower().endswith('.prt')
        and not os.path.exists(p)
    ):
      return True
    if os.path.exists(p) and not os.access(p, os.W_OK):
      return True
    return False

  if (
      not _has_close_all
      and 'OpenBaseDisplay' not in user_src
      and 'NewBaseDisplay' not in user_src
      and _gemcad_safe_wp(session) is None
      and ACTIVE_PART_PATH
  ):
    try:
      _cold_ro = _gemcad_is_readonly_or_tc(ACTIVE_PART_PATH)
      if (
          os.path.isfile(ACTIVE_PART_PATH)
          and os.path.getsize(ACTIVE_PART_PATH) > 10000
      ):
        if not _cold_ro:
          try:
            os.chmod(ACTIVE_PART_PATH, 0o666)
          except OSError:
            pass
        session.Parts.OpenBaseDisplay(ACTIVE_PART_PATH)
      elif not _cold_ro:
        if os.path.isfile(ACTIVE_PART_PATH):
          os.chmod(ACTIVE_PART_PATH, 0o666)
          os.remove(ACTIVE_PART_PATH)
        os.makedirs(os.path.dirname(ACTIVE_PART_PATH), exist_ok=True)
        session.Parts.NewBaseDisplay(
            ACTIVE_PART_PATH, NXOpen.BasePart.Units.Millimeters
        )
    except Exception:
      pass
  result = {}
  ns = {
      'NXOpen': NXOpen,
      'session': session,
      'work_dir': WORK_DIR,
      'active_part_path': ACTIVE_PART_PATH,
      'nx_create_plane': nx_create_plane,
      'nx_create_cylinder': nx_create_cylinder,
      'nx_create_block': nx_create_block,
      'nx_boolean': nx_boolean,
      'nx_save_part_as': nx_save_part_as,
      'nx_ask_min_dist': nx_ask_min_dist,
      'nx_enum_val': nx_enum_val,
      '_install_nx2412_compat_shims': _install_nx2412_compat_shims,
      'uf_compat': _uf_compat,
      'nx_uf': _uf_compat,
      '_gemcad_ensure_solid_body': _gemcad_ensure_solid_body,
      '_gemcad_is_readonly_or_tc': _gemcad_is_readonly_or_tc,
      '_gemcad_safe_ask_bounding_box': _gemcad_safe_ask_bounding_box,
      '_gemcad_get_ask_bounding_box': _gemcad_get_ask_bounding_box,
      '_gemcad_iter_base_features': _gemcad_iter_base_features,
      '_gemcad_set_load_components': _gemcad_set_load_components,
      'result': result,
      'RESULT': result,
  }
  try:
    exec(compile(user_src, '<nxopen_journal>', 'exec'), ns, ns)
  except Exception as _user_exc:
    _tb = traceback.format_exc()
    _err_payload = {
        'ok': False,
        'error': _gemcad_enrich_err(_user_exc, _tb, USER_SRC_RAW),
        'traceback': _tb,
    }
    _rt_info = _gemcad_cold_runtime_introspect(_user_exc, ns, user_src)
    if _rt_info:
      _err_payload['runtime_introspection'] = _rt_info
    _gemcad_write_json_atomic(OUT_JSON, _err_payload)
    setattr(_user_exc, '_gemcad_err_written', True)
    raise
  _wp_after = _gemcad_safe_wp(session)
  if _undo_mark is not None and not _has_close_all and _wp_after is not None:
    try:
      _m_ok = _gemcad_does_undo_mark_exist(session, _undo_mark, UNDO_LABEL)
      if _m_ok and hasattr(session, 'UpdateManager'):
        session.UpdateManager.DoUpdate(_undo_mark)
    except Exception:
      pass
  out_res = ns.get('result', result)
  if isinstance(ns.get('RESULT'), dict) and ns['RESULT'] is not out_res:
    if isinstance(out_res, dict):
      out_res.update(ns['RESULT'])
    else:
      out_res = ns['RESULT']
  if isinstance(out_res, dict):
    out_res.setdefault('undo_mark_label', UNDO_LABEL)
  _gemcad_write_json_atomic(
      OUT_JSON, {'ok': True, 'undo_mark_label': UNDO_LABEL, 'result': out_res}
  )


if __name__ == '__main__':
  try:
    _gemcad_run()
  except Exception as exc:
    if not getattr(exc, '_gemcad_err_written', False):
      _tb = traceback.format_exc()
      _gemcad_write_json_atomic(
          OUT_JSON,
          {
              'ok': False,
              'error': _gemcad_enrich_err(exc, _tb, USER_SRC_RAW),
              'traceback': _tb,
          },
      )
    raise
