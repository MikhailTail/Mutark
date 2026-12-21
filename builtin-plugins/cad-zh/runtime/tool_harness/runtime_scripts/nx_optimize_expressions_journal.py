"""NXOpen expression-optimization journal template rendered by `nx_pool_daemon.py`."""

# pylint: disable=broad-exception-caught,g-import-not-at-top,undefined-variable

import importlib
import os
import NXOpen

try:
  import NXOpen.UF
except Exception:
  pass
opt_p = __GEMCAD_OPT_PART_PATH__
is_live = __GEMCAD_OPT_IS_LIVE__
do_save = __GEMCAD_OPT_DO_SAVE__
dens_kg_m3 = __GEMCAD_OPT_DENS_KG_M3__
raw_updates = __GEMCAD_OPT_RAW_UPDATES__
sup_req = __GEMCAD_OPT_SUP_REQ__
unsup_req = __GEMCAD_OPT_UNSUP_REQ__
wp = getattr(getattr(session, 'Parts', None), 'Work', None)
if wp is not None and bool(getattr(wp, 'IsDisposed', False)):
  wp = None
if not is_live and opt_p:
  if '_gemcad_open_or_activate_part' in globals():
    wp = _gemcad_open_or_activate_part(
        session,
        opt_p,
        create_if_missing=False,
        make_displayed=True,
        protect_user_session=globals().get('protect_user_session', False),
    )
  elif os.path.isfile(opt_p):
    try:
      wp, _ = session.Parts.OpenBaseDisplay(opt_p)
    except Exception:
      pass
if wp is None:
  _parts_c = getattr(session, 'Parts', None)
  _wp_c = getattr(_parts_c, 'Work', None) if _parts_c is not None else None
  if _wp_c is not None and not bool(getattr(_wp_c, 'IsDisposed', False)):
    wp = _wp_c
if wp is None:
  _parts_c = getattr(session, 'Parts', None)
  _dp = getattr(_parts_c, 'Display', None) if _parts_c is not None else None
  if _dp is not None and not bool(getattr(_dp, 'IsDisposed', False)):
    try:
      _parts_c.SetWork(_dp)
    except Exception:
      pass
    wp = getattr(_parts_c, 'Work', None) or _dp
if wp is None and opt_p:
  if '_gemcad_open_or_activate_part' in globals():
    wp = _gemcad_open_or_activate_part(
        session,
        opt_p,
        create_if_missing=False,
        make_displayed=True,
        protect_user_session=globals().get(
            'protect_user_session', bool(is_live)
        ),
    )
  elif os.path.isfile(opt_p):
    try:
      wp, _ = session.Parts.OpenBaseDisplay(opt_p)
    except Exception:
      pass
applied_warm = {}
applied_live = applied_warm
failed_updates = {}
missing_features = []
live_expressions = {}
feat_list = []
bodies_out = []
bbox_mm = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
dims_mm = {'dx': 0.0, 'dy': 0.0, 'dz': 0.0}
centroid_mm = [0.0, 0.0, 0.0]
solid_body_count = 0
vol_mm3 = 0.0
area_mm2 = 0.0
mass_kg = 0.0
mass_g = 0.0
update_errors = 0
update_error_message = ''
part_path_out = ''
if wp is None:
  result = {
      'status': 'error',
      'ok': False,
      'error': (
          'No active Siemens NX work part open for expression optimization.'
      ),
      'applied': applied_warm,
      'applied_live': applied_live,
      'failed_updates': failed_updates,
      'update_errors': 0,
  }
else:
  try:
    part_path_out = str(getattr(wp, 'FullPath', '') or opt_p or '')
  except Exception:
    part_path_out = str(opt_p or '')

  def _find_nx_unit(uc, *names):
    for _un in names:
      try:
        _u = uc.FindObject(_un)
        if _u is not None:
          return _u
      except Exception:
        pass
    return None

  _expr_mk = None
  try:
    _mv = getattr(getattr(NXOpen, 'Session', None), 'MarkVisibility', None)
    if _mv is not None and hasattr(session, 'SetUndoMark'):
      _expr_mk = session.SetUndoMark(_mv.Invisible, 'GemCAD:ExprUpdate')
  except Exception:
    _expr_mk = None
  _uc = getattr(wp, 'UnitCollection', None)
  unit_mm = (
      _find_nx_unit(_uc, 'MilliMeter', 'Millimeter')
      if _uc is not None
      else None
  )
  _expr_ci = {}
  try:
    for _ex_it in wp.Expressions:
      _nm = str(getattr(_ex_it, 'Name', '') or '')
      if _nm:
        _expr_ci[_nm.lower()] = _ex_it
  except Exception:
    pass
  for ek, ev in raw_updates.items():
    ek_str = str(ek).strip()
    try:
      ex = None
      try:
        ex = wp.Expressions.FindObject(ek_str)
      except Exception:
        ex = _expr_ci.get(ek_str.lower())
      if ex is None:
        ex = _expr_ci.get(ek_str.lower())
      if ex is None:
        raise KeyError(f'Expression {ek_str!r} not found in work part.')
      ex_unit = getattr(ex, 'Units', None)
      rhs_str = str(ev)
      edited = False
      _edit_err = None
      if ex_unit is not None and hasattr(wp.Expressions, 'EditWithUnits'):
        try:
          wp.Expressions.EditWithUnits(ex, ex_unit, rhs_str)
          edited = True
        except Exception as _u_exc:
          _edit_err = _u_exc
          edited = False
      if not edited:
        try:
          wp.Expressions.Edit(ex, rhs_str)
          edited = True
        except Exception as _e_exc:
          _edit_err = _e_exc
          if unit_mm is not None and hasattr(wp.Expressions, 'EditWithUnits'):
            wp.Expressions.EditWithUnits(ex, unit_mm, rhs_str)
            edited = True
          else:
            raise _e_exc
      if edited:
        try:
          applied_warm[ek_str] = float(ev)
        except (TypeError, ValueError):
          applied_warm[ek_str] = rhs_str
      elif _edit_err is not None:
        raise _edit_err
    except Exception as _ex_err:
      failed_updates[ek_str] = str(_ex_err)
  to_sup = []
  to_unsup = []
  if sup_req or unsup_req:
    f_map = {}
    for _ft in getattr(wp, 'Features', []):
      _jid = str(getattr(_ft, 'JournalIdentifier', '') or '')
      _fnm = str(getattr(_ft, 'Name', '') or '')
      if _jid:
        f_map[_jid] = _ft
        f_map[_jid.lower()] = _ft
      if _fnm:
        f_map[_fnm] = _ft
        f_map[_fnm.lower()] = _ft
    for _n in sup_req:
      _hit = f_map.get(_n) or f_map.get(_n.lower())
      if _hit is not None:
        to_sup.append(_hit)
      else:
        missing_features.append(f'suppress:{_n}')
    for _n in unsup_req:
      _hit = f_map.get(_n) or f_map.get(_n.lower())
      if _hit is not None:
        to_unsup.append(_hit)
      else:
        missing_features.append(f'unsuppress:{_n}')
    if to_sup:
      wp.Features.SuppressFeatures(to_sup)
    if to_unsup:
      wp.Features.UnsuppressFeatures(to_unsup)
  did_mutate = bool(applied_warm or to_sup or to_unsup)
  if did_mutate:
    try:
      _prefs = getattr(session, 'Preferences', None)
      _mod_p = getattr(_prefs, 'Modeling', None) if _prefs is not None else None
      if _mod_p is not None and hasattr(_mod_p, 'UpdatePending'):
        _mod_p.UpdatePending = False
    except Exception:
      pass
    if hasattr(session, 'UpdateManager'):
      try:
        if _expr_mk is None and hasattr(session, 'SetUndoMark'):
          _mv = getattr(
              getattr(NXOpen, 'Session', None), 'MarkVisibility', None
          )
          if _mv is not None:
            _expr_mk = session.SetUndoMark(_mv.Invisible, 'GemCAD:ExprUpdate')
        _err_cnt = session.UpdateManager.DoUpdate(_expr_mk)
        update_errors = int(_err_cnt or 0)
      except Exception as _upd_exc:
        update_error_message = str(_upd_exc)
        update_errors = max(update_errors, 1)
  uf_sess = None
  try:
    _uf_mod = getattr(NXOpen, 'UF', None)
    if _uf_mod is None:
      _uf_mod = importlib.import_module('NXOpen.UF')
    _uf_cls = getattr(_uf_mod, 'UFSession', None)
    if _uf_cls is not None and hasattr(_uf_cls, 'GetUFSession'):
      uf_sess = _uf_cls.GetUFSession()
  except Exception:
    uf_sess = None
  if is_live and did_mutate and uf_sess is not None:
    try:
      if hasattr(uf_sess, 'Disp') and hasattr(uf_sess.Disp, 'Refresh'):
        uf_sess.Disp.Refresh()
    except Exception:
      pass
  if did_mutate and do_save:
    try:
      _ro = (
          '_gemcad_is_readonly_or_tc' in globals()
          and _gemcad_is_readonly_or_tc(part_path_out)
      )
      if not _ro:
        if part_path_out and os.path.isfile(part_path_out):
          try:
            os.chmod(part_path_out, 0o666)
          except OSError:
            pass
        _norm_opt_p = (
            '/' + str(part_path_out or '').replace(chr(92), '/').lower() + '/'
        )
        _is_opt_sandbox = '/gemcad_sandboxes/' in _norm_opt_p
        _opt_save_opts = getattr(
            getattr(session, 'Parts', None), 'SaveOptions', None
        )
        _prev_opt_cgm = None
        _changed_opt_cgm = False
        if (
            _is_opt_sandbox
            and _opt_save_opts is not None
            and hasattr(_opt_save_opts, 'DrawingCgmData')
        ):
          try:
            _prev_opt_cgm = _opt_save_opts.DrawingCgmData
            _opt_save_opts.DrawingCgmData = False
            _changed_opt_cgm = True
          except Exception:
            _changed_opt_cgm = False
        try:
          wp.Save(
              NXOpen.BasePart.SaveComponents.TrueValue,
              NXOpen.BasePart.CloseAfterSave.FalseValue,
          )
        finally:
          if _changed_opt_cgm:
            try:
              _opt_save_opts.DrawingCgmData = _prev_opt_cgm
            except Exception:
              pass
    except Exception:
      pass
  try:
    for ex_obj in wp.Expressions:
      e_name = str(getattr(ex_obj, 'Name', '') or '')
      if not e_name or len(live_expressions) >= 120:
        continue
      try:
        live_expressions[e_name] = float(getattr(ex_obj, 'Value', 0.0))
      except Exception:
        live_expressions[e_name] = str(
            getattr(ex_obj, 'RightHandSide', '') or ''
        )
  except Exception:
    pass
  try:
    for _ft in getattr(wp, 'Features', []):
      if len(feat_list) >= 80:
        break
      feat_list.append({
          'journal_identifier': str(
              getattr(_ft, 'JournalIdentifier', '') or ''
          ),
          'name': str(getattr(_ft, 'Name', '') or ''),
          'feature_type': str(getattr(_ft, 'FeatureType', '') or ''),
          'suppressed': bool(getattr(_ft, 'Suppressed', False)),
      })
  except Exception:
    pass
  try:
    _part_units = str(getattr(wp, 'PartUnits', '') or '').lower()
    _scale_mm = 25.4 if _part_units.endswith('inches') else 1.0
    s_bodies = [
        b for b in getattr(wp, 'Bodies', []) if getattr(b, 'IsSolidBody', False)
    ]
    solid_body_count = len(s_bodies)
    if s_bodies:
      if uf_sess is not None:
        _mg = getattr(uf_sess, 'ModlGeneral', getattr(uf_sess, 'Modl', None))
        _bb_fn = (
            getattr(_mg, 'AskBoundingBox', None) if _mg is not None else None
        )
        if callable(_bb_fn):
          _bmin = [1e18, 1e18, 1e18]
          _bmax = [-1e18, -1e18, -1e18]
          _any_bb = False
          for _bd in s_bodies:
            try:
              _bb6 = _bb_fn(getattr(_bd, 'Tag', _bd))
              if _bb6 and len(_bb6) >= 6:
                _lo = [round(float(_bb6[i]) * _scale_mm, 4) for i in range(3)]
                _hi = [
                    round(float(_bb6[i + 3]) * _scale_mm, 4) for i in range(3)
                ]
                for _ax in range(3):
                  _bmin[_ax] = min(_bmin[_ax], _lo[_ax])
                  _bmax[_ax] = max(_bmax[_ax], _hi[_ax])
                _any_bb = True
                bodies_out.append({
                    'journal_identifier': str(
                        getattr(_bd, 'JournalIdentifier', '') or ''
                    ),
                    'name': str(getattr(_bd, 'Name', '') or ''),
                    'tag': int(getattr(_bd, 'Tag', 0) or 0),
                    'bounding_box_mm': [_lo, _hi],
                    'dimensions_mm': {
                        'dx': round(_hi[0] - _lo[0], 4),
                        'dy': round(_hi[1] - _lo[1], 4),
                        'dz': round(_hi[2] - _lo[2], 4),
                    },
                })
            except Exception:
              pass
          if _any_bb:
            bbox_mm = [_bmin, _bmax]
            dims_mm = {
                'dx': round(_bmax[0] - _bmin[0], 4),
                'dy': round(_bmax[1] - _bmin[1], 4),
                'dz': round(_bmax[2] - _bmin[2], 4),
            }
      _mm = getattr(wp, 'MeasureManager', None)
      if _mm is not None and _uc is not None:
        u_a = _find_nx_unit(_uc, 'SquareMilliMeter', 'SquareMillimeter')
        u_v = _find_nx_unit(_uc, 'CubicMilliMeter', 'CubicMillimeter')
        u_m = _find_nx_unit(_uc, 'Kilogram')
        u_l = unit_mm
        _mp = None
        try:
          if (
              u_a is not None
              and u_v is not None
              and u_m is not None
              and u_l is not None
          ):
            _mp = _mm.NewMassProperties([u_a, u_v, u_m, u_l], 0.99, s_bodies)
        except Exception:
          _mp = None
        if _mp is None:
          _mp = _mm.NewMassProperties([u_l, u_v, u_a], 0.99, s_bodies)
        vol_mm3 = float(getattr(_mp, 'Volume', 0.0) or 0.0)
        area_mm2 = float(getattr(_mp, 'Area', 0.0) or 0.0)
        _cent = getattr(_mp, 'Centroid', None)
        if _cent is not None:
          centroid_mm = [
              round(float(_cent.X), 4),
              round(float(_cent.Y), 4),
              round(float(_cent.Z), 4),
          ]
        try:
          if hasattr(_mp, 'Dispose'):
            _mp.Dispose()
        except Exception:
          pass
        mass_kg = round(vol_mm3 * 1e-9 * dens_kg_m3, 6)
        mass_g = round(mass_kg * 1000.0, 3)
  except Exception:
    pass
  has_script_failure = bool(
      failed_updates
      or missing_features
      or update_errors > 0
      or update_error_message
  )
  err_parts = []
  if failed_updates:
    err_parts.append(f'Failed expressions: {failed_updates}')
  if missing_features:
    err_parts.append(f'Missing features: {missing_features}')
  if update_errors > 0 or update_error_message:
    err_parts.append(
        update_error_message
        or f'UpdateManager.DoUpdate reported {update_errors} error(s).'
    )
  result = {
      'status': 'error' if has_script_failure else 'ok',
      'ok': not has_script_failure,
      'part_path': part_path_out,
      'applied': applied_warm,
      'applied_live': applied_live,
      'failed_updates': failed_updates,
      'missing_features': missing_features,
      'expressions': live_expressions,
      'features': feat_list,
      'solid_body_count': solid_body_count,
      'bodies': bodies_out,
      'bounding_box_mm': bbox_mm,
      'dimensions_mm': dims_mm,
      'volume_mm3': round(vol_mm3, 3),
      'surface_area_mm2': round(area_mm2, 3),
      'density_kg_m3': dens_kg_m3,
      'mass_kg': mass_kg,
      'mass_g': mass_g,
      'centroid_mm': centroid_mm,
      'update_errors': update_errors,
      'update_error_message': update_error_message,
  }
  if has_script_failure:
    result['error'] = '; '.join(err_parts)
