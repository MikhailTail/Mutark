"""Fast (<2 ms) pure-stdlib static preflight checks for CAD Python scripts.

Catches unambiguous Python syntax errors, Python 3.11 f-string backslash
incompatibilities, lexical `UnboundLocalError` bugs, unimported standard-library
module references, and (for suites with a closed injected namespace) undefined
names before dispatching to a remote Windows CAD worker or local OCCT venv.

Design invariants:
  - Pure Python stdlib (`ast`, `builtins`) — zero subprocesses or CAD imports.
  - Zero false positives: skips undefined-name and unimported-stdlib checks when
    a script uses wildcard imports (`from ... import *`) or dynamic evaluation
    (`exec`, `eval`, `globals`, `locals`, `vars`, `__import__`), skips inside
    `try:` blocks, and never guesses unverified CAD API bans.
"""

from __future__ import annotations

import ast
import builtins
from collections.abc import Callable, Collection, Mapping, Sequence
import re
from typing import Any

COMMON_STDLIB_MODULES: frozenset[str] = frozenset({
    "base64",
    "collections",
    "csv",
    "datetime",
    "functools",
    "glob",
    "hashlib",
    "io",
    "itertools",
    "json",
    "math",
    "os",
    "pathlib",
    "re",
    "shutil",
    "struct",
    "subprocess",
    "sys",
    "tempfile",
    "time",
    "traceback",
})

_PYTHON_BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins)) | frozenset({
    "__annotations__",
    "__builtins__",
    "__doc__",
    "__loader__",
    "__name__",
    "__package__",
    "__spec__",
})

_DYNAMIC_SCOPE_CALLS: frozenset[str] = frozenset({
    "__import__",
    "eval",
    "exec",
    "globals",
    "locals",
    "vars",
})

# Known CAD/math packages whose wildcard imports (`from <pkg> import *`) never
# bind Python stdlib module objects (`math`, `json`, `os`, etc.).
_SAFE_WILDCARD_STDLIB_PKGS: frozenset[str] = frozenset({
    "OCP",
    "bd_warehouse",
    "build123d",
    "cadquery",
    "math",
})
_WILDCARD_SKIPPED_STDLIB: frozenset[str] = frozenset({"io"})

# Exact globals pre-injected by `opensource_cad_tools.py` for
# `cadquery_or_build123d_execute`.
OPENSOURCE_BASE_GLOBALS: frozenset[str] = frozenset({
    "gemcad_exact_clearance",
    "gemcad_load_step_cached",
    "work_dir",
})

BUILD123D_PRELUDE_GLOBALS: frozenset[str] = (
    OPENSOURCE_BASE_GLOBALS
    | frozenset({
        "Align",
        "Axis",
        "BallJoint",
        "Box",
        "BuildLine",
        "BuildPart",
        "BuildSketch",
        "CenterArc",
        "Circle",
        "Compound",
        "Cone",
        "Cylinder",
        "CylindricalJoint",
        "Edge",
        "Face",
        "GeomType",
        "GridLocations",
        "HexLocations",
        "Joint",
        "Line",
        "LinearJoint",
        "Location",
        "Locations",
        "Mode",
        "OCP",
        "Part",
        "Plane",
        "PolarLocations",
        "Polygon",
        "Polyline",
        "Pos",
        "RadiusArc",
        "Rectangle",
        "RectangleRounded",
        "RegularPolygon",
        "RevoluteJoint",
        "RigidJoint",
        "Rot",
        "Rotation",
        "Select",
        "Shape",
        "ShapeList",
        "Shell",
        "Sketch",
        "Solid",
        "SortBy",
        "Sphere",
        "Spline",
        "ThreePointArc",
        "Torus",
        "Transition",
        "Vector",
        "Vertex",
        "Wedge",
        "Wire",
        "add",
        "bd",
        "chamfer",
        "export_step",
        "export_stl",
        "extrude",
        "fillet",
        "import_step",
        "loft",
        "make_face",
        "mirror",
        "offset",
        "revolve",
        "shell",
        "sweep",
    })
)

CADQUERY_PRELUDE_GLOBALS: frozenset[str] = OPENSOURCE_BASE_GLOBALS

CATIA_PRELUDE_GLOBALS: frozenset[str] = frozenset({
    "active_doc",
    "active_editor",
    "catia",
    "result",
})

NX_LIVE_PREIMPORTED_STDLIB: frozenset[str] = frozenset({
    "ast",
    "ctypes",
    "gc",
    "importlib",
    "json",
    "math",
    "os",
    "re",
    "sys",
    "traceback",
})

_MAX_ISSUES = 8


def _add_target_names(target: ast.AST | None, out: set[str]) -> None:
  """Collects simple bound variable names from an assignment/for/with target."""
  if target is None:
    return
  if isinstance(target, ast.Name):
    out.add(target.id)
  elif isinstance(target, (ast.Tuple, ast.List)):
    for elt in target.elts:
      _add_target_names(elt, out)
  elif isinstance(target, ast.Starred):
    _add_target_names(target.value, out)


def _add_pattern_names(pattern: ast.AST | None, out: set[str]) -> None:
  """Collects variable names bound by structural `match`/`case` patterns."""
  if pattern is None:
    return
  for attr in ("name", "rest"):
    val = getattr(pattern, attr, None)
    if val:
      out.add(val)
  nested = getattr(pattern, "pattern", None)
  if nested is not None:
    _add_pattern_names(nested, out)
  for seq_attr in ("patterns", "kwd_patterns"):
    for pat in getattr(pattern, seq_attr, ()) or ():
      _add_pattern_names(pat, out)


def _add_import_names(stmt: ast.Import | ast.ImportFrom, out: set[str]) -> None:
  """Adds binding names introduced by `Import` or `ImportFrom`."""
  if isinstance(stmt, ast.Import):
    for alias in stmt.names:
      out.add(alias.asname or alias.name.split(".")[0])
  else:
    for alias in stmt.names:
      if alias.name != "*":
        out.add(alias.asname or alias.name)


def _scan_target_containers(
    target: ast.AST,
    scan_expr_fn: Callable[[ast.AST | None], None],
) -> None:
  """Scans index/attribute sub-expressions inside assignment targets."""
  if isinstance(target, ast.Subscript):
    scan_expr_fn(target.value)
    scan_expr_fn(target.slice)
  elif isinstance(target, ast.Attribute):
    scan_expr_fn(target.value)
  elif isinstance(target, (ast.Tuple, ast.List)):
    for elt in target.elts:
      _scan_target_containers(elt, scan_expr_fn)
  elif isinstance(target, ast.Starred):
    _scan_target_containers(target.value, scan_expr_fn)


def _scan_comprehension(
    expr: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
    base_locals: Collection[str],
    scan_expr_fn: Callable[[ast.AST | None, frozenset[str]], None],
) -> None:
  """Scans generator iterables, filter conditions, and element expressions."""
  cur = set(base_locals)
  for gen in expr.generators:
    scan_expr_fn(gen.iter, frozenset(cur))
    _add_target_names(gen.target, cur)
    for cond in gen.ifs:
      scan_expr_fn(cond, frozenset(cur))
  frozen_cur = frozenset(cur)
  if isinstance(expr, ast.DictComp):
    scan_expr_fn(expr.key, frozen_cur)
    scan_expr_fn(expr.value, frozen_cur)
  else:
    scan_expr_fn(expr.elt, frozen_cur)


def _collect_arg_names(args: ast.arguments) -> set[str]:
  """Collects all parameter names declared by a function or lambda."""
  names: set[str] = set()
  for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
    names.add(arg.arg)
  if args.vararg:
    names.add(args.vararg.arg)
  if args.kwarg:
    names.add(args.kwarg.arg)
  return names


def _collect_scope_bindings(
    stmts: Sequence[ast.stmt],
    *,
    value_bindings_only: bool = False,
) -> tuple[set[str], set[str]]:
  """Collects `(bound_names, global_or_nonlocal_names)` in one lexical scope.

  Does not descend into nested `FunctionDef`, `AsyncFunctionDef`, `ClassDef`,
  or `Lambda` bodies (though `NamedExpr` inside comprehensions binds in the
  enclosing scope per PEP 572).

  Args:
    stmts: Statements directly belonging to a module, function, or class scope.
    value_bindings_only: When True, ignores `def`/`class`/`import`/`global`/
      `nonlocal`/`del`/handler/annotation-only names and stdlib `from ...`
      imports, returning only names bound to runtime values at top level.

  Returns:
    Tuple `(bound_names, global_or_nonlocal_names)`.
  """
  bound: set[str] = set()
  declared_external: set[str] = set()
  try_types: tuple[type[ast.AST], ...] = (ast.Try,)
  try_star_cls = getattr(ast, "TryStar", None)
  if try_star_cls is not None:
    try_types = (ast.Try, try_star_cls)

  def _walk_expr_for_walrus(expr: ast.AST | None) -> None:
    if expr is None or isinstance(expr, ast.Lambda):
      return
    if isinstance(expr, ast.NamedExpr):
      _add_target_names(expr.target, bound)
    for child in ast.iter_child_nodes(expr):
      _walk_expr_for_walrus(child)

  def _walk_stmt(stmt: ast.stmt) -> None:
    if value_bindings_only and isinstance(
        stmt,
        (
            ast.Import,
            ast.FunctionDef,
            ast.AsyncFunctionDef,
            ast.ClassDef,
            ast.Global,
            ast.Nonlocal,
        ),
    ):
      return
    if isinstance(stmt, (ast.Global, ast.Nonlocal)):
      declared_external.update(stmt.names)
      return
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
      bound.add(stmt.name)
      for dec in stmt.decorator_list:
        _walk_expr_for_walrus(dec)
      for dval in (*stmt.args.defaults, *stmt.args.kw_defaults):
        _walk_expr_for_walrus(dval)
      return
    if isinstance(stmt, ast.ClassDef):
      bound.add(stmt.name)
      for dec in stmt.decorator_list:
        _walk_expr_for_walrus(dec)
      for base in stmt.bases:
        _walk_expr_for_walrus(base)
      for kw in stmt.keywords:
        _walk_expr_for_walrus(kw.value)
      return
    if isinstance(stmt, ast.Import):
      _add_import_names(stmt, bound)
      return
    if isinstance(stmt, ast.ImportFrom):
      mod = (stmt.module or "").strip()
      root_pkg = mod.split(".", 1)[0] if mod else ""
      is_known_non_value_pkg = (
          value_bindings_only
          and stmt.level == 0
          and bool(root_pkg)
          and (
              root_pkg == "__future__"
              or root_pkg in COMMON_STDLIB_MODULES
              or root_pkg in _SAFE_WILDCARD_STDLIB_PKGS
          )
      )
      if not is_known_non_value_pkg:
        _add_import_names(stmt, bound)
      return
    if isinstance(stmt, ast.Assign):
      for tgt in stmt.targets:
        _add_target_names(tgt, bound)
      _walk_expr_for_walrus(stmt.value)
      return
    if isinstance(stmt, ast.AugAssign):
      _add_target_names(stmt.target, bound)
      _walk_expr_for_walrus(stmt.value)
      return
    if isinstance(stmt, ast.AnnAssign):
      if (
          not value_bindings_only
          and stmt.simple
          and isinstance(stmt.target, ast.Name)
      ):
        bound.add(stmt.target.id)
        _walk_expr_for_walrus(stmt.value)
      elif stmt.value is not None:
        _add_target_names(stmt.target, bound)
        _walk_expr_for_walrus(stmt.value)
      return
    if isinstance(stmt, ast.Delete) and not value_bindings_only:
      for tgt in stmt.targets:
        if isinstance(tgt, ast.Name):
          bound.add(tgt.id)
      return
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
      _add_target_names(stmt.target, bound)
      _walk_expr_for_walrus(stmt.iter)
      for child_s in (*stmt.body, *stmt.orelse):
        _walk_stmt(child_s)
      return
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
      for item in stmt.items:
        _walk_expr_for_walrus(item.context_expr)
        _add_target_names(item.optional_vars, bound)
      for child_s in stmt.body:
        _walk_stmt(child_s)
      return
    if isinstance(stmt, (ast.If, ast.While)):
      _walk_expr_for_walrus(stmt.test)
      for child_s in (*stmt.body, *stmt.orelse):
        _walk_stmt(child_s)
      return
    if isinstance(stmt, try_types):
      for attr in ("body", "orelse", "finalbody"):
        for child_s in getattr(stmt, attr, ()):
          _walk_stmt(child_s)
      for handler in getattr(stmt, "handlers", ()):
        if handler.name and not value_bindings_only:
          bound.add(handler.name)
        for child_s in handler.body:
          _walk_stmt(child_s)
      return
    match_cls = getattr(ast, "Match", None)
    if match_cls is not None and isinstance(stmt, match_cls):
      _walk_expr_for_walrus(stmt.subject)
      for case in stmt.cases:
        _add_pattern_names(case.pattern, bound)
        _walk_expr_for_walrus(case.guard)
        for child_s in case.body:
          _walk_stmt(child_s)
      return
    for child in ast.iter_child_nodes(stmt):
      if isinstance(child, ast.expr):
        _walk_expr_for_walrus(child)

  for s in stmts:
    _walk_stmt(s)
  return bound, declared_external


def _has_dynamic_eval_or_scope_calls(tree: ast.AST) -> bool:
  """Returns True when script uses dynamic exec/eval/globals/locals/vars."""
  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id in _DYNAMIC_SCOPE_CALLS
    ):
      return True
  return False


def _inspect_wildcard_imports(tree: ast.AST) -> tuple[bool, bool]:
  """Returns `(has_any_wildcard, has_unknown_wildcard)` for `import *`."""
  has_any = False
  has_unknown = False
  for node in ast.walk(tree):
    if isinstance(node, ast.ImportFrom) and any(
        a.name == "*" for a in node.names
    ):
      has_any = True
      mod = (node.module or "").strip()
      root_pkg = mod.split(".", 1)[0] if mod else ""
      is_safe_wc = (
          not node.level
          and bool(mod)
          and (root_pkg == "OCP" or mod in _SAFE_WILDCARD_STDLIB_PKGS)
      )
      if not is_safe_wc:
        has_unknown = True
  return has_any, has_unknown


def _has_dynamic_scope_constructs(tree: ast.AST) -> bool:
  """Returns True when script uses wildcard imports or dynamic exec/eval."""
  if _has_dynamic_eval_or_scope_calls(tree):
    return True
  has_any_wc, _ = _inspect_wildcard_imports(tree)
  return has_any_wc


def _has_future_annotations(tree: ast.Module) -> bool:
  """Returns True when `from __future__ import annotations` is active."""
  for stmt in tree.body:
    if (
        isinstance(stmt, ast.ImportFrom)
        and stmt.module == "__future__"
        and any(a.name == "annotations" for a in stmt.names)
    ):
      return True
  return False


def _check_py311_fstring_backslashes(
    src: str, tree: ast.AST
) -> list[dict[str, Any]]:
  """Flags backslashes inside f-string `{...}` expressions (Python <=3.11)."""
  issues: list[dict[str, Any]] = []
  for node in ast.walk(tree):
    if isinstance(node, ast.FormattedValue):
      seg = ast.get_source_segment(src, node.value) or ""
      if "\\" in seg:
        issues.append({
            "line": int(getattr(node, "lineno", 1)),
            "code": "py311_fstring_backslash",
            "message": (
                "F-string expression contains a backslash, which raises"
                " SyntaxError on Python 3.11 runtimes."
            ),
            "fix": (
                "Bind strings or escapes containing backslashes (e.g."
                " `sep = '\\n'`) to a variable before the f-string instead of"
                " placing them inside `{...}`."
            ),
        })
        if len(issues) >= _MAX_ISSUES:
          break
  return issues


def _check_lexical_unbound_locals(tree: ast.AST) -> list[dict[str, Any]]:
  """Finds guaranteed `UnboundLocalError` reads on sequential function prefixes.

  Only inspects the unconditional leading statements of each function body
  before control-flow branches, guaranteeing zero false positives.

  Args:
    tree: Parsed Python AST.

  Returns:
    List of structured preflight issue dicts.
  """
  issues: list[dict[str, Any]] = []
  seen: set[tuple[int, str]] = set()

  def _record(lineno: int, name: str, is_aug: bool = False) -> None:
    key = (lineno, name)
    if key in seen or len(issues) >= _MAX_ISSUES:
      return
    seen.add(key)
    if is_aug:
      hint = (
          f"Initialize `{name}` before augmenting it, or declare"
          f" `global {name}` / `nonlocal {name}` if mutating an outer variable."
      )
    else:
      hint = (
          f"Assign `{name}` before reading it, rename the local variable if"
          f" it shadows an outer variable, or declare `global {name}` /"
          f" `nonlocal {name}`."
      )
    issues.append({
        "line": lineno,
        "code": "unbound_local_error",
        "message": (
            f"Local variable `{name}` is referenced before assignment inside"
            " function body (guaranteed UnboundLocalError)."
        ),
        "fix": hint,
    })

  def _scan_expr(
      expr: ast.AST | None,
      local_assigned: set[str],
      definitely_bound: set[str],
      declared_external: set[str],
      comp_locals: frozenset[str] = frozenset(),
  ) -> None:
    if expr is None:
      return
    if isinstance(expr, ast.Lambda):
      for dval in (*expr.args.defaults, *expr.args.kw_defaults):
        _scan_expr(
            dval,
            local_assigned,
            definitely_bound,
            declared_external,
            comp_locals,
        )
      return
    if isinstance(
        expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    ):
      _scan_comprehension(
          expr,
          comp_locals,
          lambda sub, comprehension_locals: _scan_expr(
              sub,
              local_assigned,
              definitely_bound,
              declared_external,
              comprehension_locals,
          ),
      )
      return
    if isinstance(expr, ast.NamedExpr):
      _scan_expr(
          expr.value,
          local_assigned,
          definitely_bound,
          declared_external,
          comp_locals,
      )
      _add_target_names(expr.target, definitely_bound)
      return
    if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
      if (
          expr.id in local_assigned
          and expr.id not in definitely_bound
          and expr.id not in declared_external
          and expr.id not in comp_locals
      ):
        _record(int(getattr(expr, "lineno", 1)), expr.id)
      return
    for child in ast.iter_child_nodes(expr):
      _scan_expr(
          child,
          local_assigned,
          definitely_bound,
          declared_external,
          comp_locals,
      )

  def _make_expr_scanner(
      local_assigned: set[str],
      definitely_bound: set[str],
      declared_external: set[str],
  ) -> Callable[[ast.AST | None], None]:
    def _scan(expr_node: ast.AST | None) -> None:
      _scan_expr(expr_node, local_assigned, definitely_bound, declared_external)

    return _scan

  for node in ast.walk(tree):
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
      continue
    local_assigned, declared_external = _collect_scope_bindings(node.body)
    definitely_bound = _collect_arg_names(node.args)
    scan_fn = _make_expr_scanner(
        local_assigned, definitely_bound, declared_external
    )
    for stmt in node.body:
      if isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
        continue
      if isinstance(stmt, (ast.Import, ast.ImportFrom)):
        _add_import_names(stmt, definitely_bound)
        continue
      if isinstance(stmt, ast.Assign):
        scan_fn(stmt.value)
        for tgt in stmt.targets:
          _scan_target_containers(tgt, scan_fn)
          _add_target_names(tgt, definitely_bound)
        continue
      if isinstance(stmt, ast.AugAssign):
        if (
            isinstance(stmt.target, ast.Name)
            and stmt.target.id in local_assigned
            and stmt.target.id not in definitely_bound
            and stmt.target.id not in declared_external
        ):
          _record(int(getattr(stmt, "lineno", 1)), stmt.target.id, is_aug=True)
        else:
          _scan_target_containers(stmt.target, scan_fn)
        scan_fn(stmt.value)
        _add_target_names(stmt.target, definitely_bound)
        continue
      if isinstance(stmt, ast.AnnAssign):
        if stmt.value is not None:
          scan_fn(stmt.value)
          _scan_target_containers(stmt.target, scan_fn)
          _add_target_names(stmt.target, definitely_bound)
        continue
      if isinstance(stmt, ast.Expr):
        scan_fn(stmt.value)
        continue
      if isinstance(stmt, ast.Return):
        scan_fn(stmt.value)
        break
      if isinstance(stmt, ast.Raise):
        scan_fn(stmt.exc)
        scan_fn(stmt.cause)
        break
      if isinstance(stmt, ast.Assert):
        scan_fn(stmt.test)
        scan_fn(stmt.msg)
        continue
      if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in stmt.decorator_list:
          scan_fn(dec)
        for dval in (*stmt.args.defaults, *stmt.args.kw_defaults):
          scan_fn(dval)
        definitely_bound.add(stmt.name)
        continue
      if isinstance(stmt, ast.ClassDef):
        for dec in stmt.decorator_list:
          scan_fn(dec)
        for base in stmt.bases:
          scan_fn(base)
        for kw in stmt.keywords:
          scan_fn(kw.value)
        definitely_bound.add(stmt.name)
        continue
      if isinstance(stmt, (ast.If, ast.While)):
        scan_fn(stmt.test)
        break
      if isinstance(stmt, (ast.For, ast.AsyncFor)):
        scan_fn(stmt.iter)
        break
      if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
          scan_fn(item.context_expr)
          _add_target_names(item.optional_vars, definitely_bound)
        break
      # Stop at Try/TryStar/Match/Delete/etc. so control flow never causes FPs.
      break
  return issues


def _check_undefined_and_stdlib_names(
    tree: ast.Module,
    *,
    known_globals: Collection[str] | None,
    check_undefined_names: bool,
    check_unimported_stdlib: bool,
    preimported_stdlib: Collection[str],
) -> list[dict[str, Any]]:
  """Checks unimported stdlib attribute accesses and undefined `Name` loads."""
  if _has_dynamic_eval_or_scope_calls(tree):
    return []
  has_any_wc, has_unknown_wc = _inspect_wildcard_imports(tree)
  eff_check_undefined = check_undefined_names and not has_any_wc
  eff_check_stdlib = check_unimported_stdlib and not has_unknown_wc
  if not eff_check_undefined and not eff_check_stdlib:
    return []

  future_ann = _has_future_annotations(tree)
  stdlib_targets = COMMON_STDLIB_MODULES - frozenset(preimported_stdlib)
  if has_any_wc:
    stdlib_targets = stdlib_targets - _WILDCARD_SKIPPED_STDLIB
  known_set = (
      (_PYTHON_BUILTIN_NAMES | frozenset(known_globals))
      if known_globals is not None
      else _PYTHON_BUILTIN_NAMES
  )
  module_bound, _ = _collect_scope_bindings(tree.body)
  base_scope = known_set | module_bound

  issues: list[dict[str, Any]] = []
  seen: set[tuple[str, str]] = set()
  reported_attr_nodes: set[int] = set()

  def _add_issue(code: str, name: str, lineno: int, msg: str, fix: str) -> None:
    key = (code, name)
    if key in seen or len(issues) >= _MAX_ISSUES:
      return
    seen.add(key)
    issues.append({
        "line": lineno,
        "code": code,
        "message": msg,
        "fix": fix,
    })

  def _visit_expr(
      expr: ast.AST | None,
      scope: frozenset[str],
      in_try: bool,
  ) -> None:
    if expr is None or in_try:
      return
    if isinstance(expr, ast.Lambda):
      for dval in (*expr.args.defaults, *expr.args.kw_defaults):
        _visit_expr(dval, scope, in_try)
      lam_scope = scope | _collect_arg_names(expr.args)
      _visit_expr(expr.body, lam_scope, in_try)
      return
    if isinstance(
        expr, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)
    ):
      _scan_comprehension(
          expr,
          scope,
          lambda sub, comprehension_locals: _visit_expr(
              sub, comprehension_locals, in_try
          ),
      )
      return
    if isinstance(expr, ast.Attribute):
      if (
          eff_check_stdlib
          and isinstance(expr.value, ast.Name)
          and isinstance(expr.value.ctx, ast.Load)
          and expr.value.id in stdlib_targets
          and expr.value.id not in scope
      ):
        mod_name = expr.value.id
        reported_attr_nodes.add(id(expr.value))
        _add_issue(
            "unimported_stdlib_module",
            mod_name,
            int(getattr(expr, "lineno", 1)),
            (
                f"References stdlib module `{mod_name}.{expr.attr}` without"
                f" importing `{mod_name}` (NameError)."
            ),
            f"Add `import {mod_name}` at the top of the script.",
        )
        return
      _visit_expr(expr.value, scope, in_try)
      return
    if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
      if id(expr) in reported_attr_nodes:
        return
      if eff_check_undefined and known_globals is not None:
        if expr.id not in scope:
          if expr.id == "cq":
            fix = "Add `import cadquery as cq` at the top of the script."
          elif expr.id in stdlib_targets:
            fix = f"Add `import {expr.id}` at the top of the script."
          else:
            fix = (
                f"Define or import `{expr.id}` before referencing it (or fix"
                " the typo)."
            )
          _add_issue(
              "undefined_name",
              expr.id,
              int(getattr(expr, "lineno", 1)),
              f"Name `{expr.id}` is not defined (NameError).",
              fix,
          )
      return
    for child in ast.iter_child_nodes(expr):
      _visit_expr(child, scope, in_try)

  def _visit_stmts(
      stmts: Sequence[ast.stmt],
      scope: frozenset[str],
      in_try: bool,
      method_enclosing_scope: frozenset[str] | None = None,
  ) -> None:
    if in_try:
      return
    for stmt in stmts:
      if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
        for dec in stmt.decorator_list:
          _visit_expr(dec, scope, in_try)
        for dval in (*stmt.args.defaults, *stmt.args.kw_defaults):
          _visit_expr(dval, scope, in_try)
        if not future_ann:
          for arg in (
              *stmt.args.posonlyargs,
              *stmt.args.args,
              *stmt.args.kwonlyargs,
          ):
            _visit_expr(arg.annotation, scope, in_try)
          if stmt.args.vararg:
            _visit_expr(stmt.args.vararg.annotation, scope, in_try)
          if stmt.args.kwarg:
            _visit_expr(stmt.args.kwarg.annotation, scope, in_try)
          _visit_expr(stmt.returns, scope, in_try)
        fn_locals, _ = _collect_scope_bindings(stmt.body)
        fn_parent = (
            method_enclosing_scope
            if method_enclosing_scope is not None
            else scope
        )
        fn_scope = fn_parent | _collect_arg_names(stmt.args) | fn_locals
        _visit_stmts(stmt.body, fn_scope, in_try)
        continue
      if isinstance(stmt, ast.ClassDef):
        for dec in stmt.decorator_list:
          _visit_expr(dec, scope, in_try)
        for base in stmt.bases:
          _visit_expr(base, scope, in_try)
        for kw in stmt.keywords:
          _visit_expr(kw.value, scope, in_try)
        cls_locals, _ = _collect_scope_bindings(stmt.body)
        cls_scope = scope | cls_locals
        _visit_stmts(
            stmt.body,
            cls_scope,
            in_try,
            method_enclosing_scope=scope,
        )
        continue
      if isinstance(stmt, ast.Try):
        # Skip `try:` bodies (often probe optional names/imports) but check
        # `orelse`/`finalbody` if desired; keeping all of Try skipped avoids
        # false positives on `try: x = ... except ...: x = ...`.
        continue
      try_star_cls = getattr(ast, "TryStar", None)
      if try_star_cls is not None and isinstance(stmt, try_star_cls):
        continue
      if isinstance(stmt, ast.AnnAssign):
        if not future_ann:
          _visit_expr(stmt.annotation, scope, in_try)
        _visit_expr(stmt.value, scope, in_try)
        if not isinstance(stmt.target, ast.Name):
          _visit_expr(stmt.target, scope, in_try)
        continue
      if isinstance(stmt, ast.If):
        _visit_expr(stmt.test, scope, in_try)
        _visit_stmts(stmt.body, scope, in_try, method_enclosing_scope)
        _visit_stmts(stmt.orelse, scope, in_try, method_enclosing_scope)
        continue
      if isinstance(stmt, ast.While):
        _visit_expr(stmt.test, scope, in_try)
        _visit_stmts(stmt.body, scope, in_try, method_enclosing_scope)
        _visit_stmts(stmt.orelse, scope, in_try, method_enclosing_scope)
        continue
      if isinstance(stmt, (ast.For, ast.AsyncFor)):
        _visit_expr(stmt.iter, scope, in_try)
        _visit_stmts(stmt.body, scope, in_try, method_enclosing_scope)
        _visit_stmts(stmt.orelse, scope, in_try, method_enclosing_scope)
        continue
      if isinstance(stmt, (ast.With, ast.AsyncWith)):
        for item in stmt.items:
          _visit_expr(item.context_expr, scope, in_try)
        _visit_stmts(stmt.body, scope, in_try, method_enclosing_scope)
        continue
      match_cls = getattr(ast, "Match", None)
      if match_cls is not None and isinstance(stmt, match_cls):
        _visit_expr(stmt.subject, scope, in_try)
        for case in stmt.cases:
          _visit_expr(case.guard, scope, in_try)
          _visit_stmts(case.body, scope, in_try, method_enclosing_scope)
        continue
      for child in ast.iter_child_nodes(stmt):
        if isinstance(child, ast.expr):
          _visit_expr(child, scope, in_try)

  _visit_stmts(tree.body, base_scope, in_try=False)
  return issues


def _check_module_level_use_before_def(
    tree: ast.Module,
    *,
    known_globals: Collection[str] | None,
) -> list[dict[str, Any]]:
  """Flags guaranteed top-level reads of module names before assignment."""
  if (
      known_globals is None
      or _has_dynamic_scope_constructs(tree)
      or any(isinstance(node, ast.Global) for node in ast.walk(tree))
  ):
    return []

  module_bound, _ = _collect_scope_bindings(tree.body)
  definitely_bound: set[str] = set(_PYTHON_BUILTIN_NAMES) | set(known_globals)
  issues: list[dict[str, Any]] = []
  seen: set[tuple[int, str]] = set()

  def _record(lineno: int, name: str, is_aug: bool = False) -> None:
    key = (lineno, name)
    if key in seen or len(issues) >= _MAX_ISSUES:
      return
    seen.add(key)
    hint = (
        f"Initialize `{name}` before augmenting it."
        if is_aug
        else f"Define `{name}` before referencing it at module top level."
    )
    issues.append({
        "line": lineno,
        "code": "use_before_assignment",
        "message": (
            f"Name `{name}` is referenced at line {lineno} before it is"
            " assigned at module top level (guaranteed NameError)."
        ),
        "fix": hint,
    })

  def _scan_expr(
      expr: ast.AST | None,
      comp_locals: frozenset[str] = frozenset(),
  ) -> None:
    if expr is None:
      return
    if isinstance(expr, ast.Lambda):
      for dval in (*expr.args.defaults, *expr.args.kw_defaults):
        _scan_expr(dval, comp_locals)
      return
    if isinstance(expr, ast.GeneratorExp):
      # In Python, only the outermost generator iterable is evaluated eagerly
      # at creation time; `elt`, filters, and inner iterables evaluate lazily
      # on iteration, so forward references inside them are valid.
      if expr.generators:
        _scan_expr(expr.generators[0].iter, comp_locals)
      return
    if isinstance(expr, (ast.ListComp, ast.SetComp, ast.DictComp)):
      _scan_comprehension(expr, comp_locals, _scan_expr)
      return
    if isinstance(expr, ast.IfExp):
      # Only `test` is evaluated eagerly; `body` and `orelse` are conditional.
      _scan_expr(expr.test, comp_locals)
      return
    if isinstance(expr, ast.BoolOp):
      # Only `values[0]` is guaranteed to evaluate; later operands short-circuit.
      if expr.values:
        _scan_expr(expr.values[0], comp_locals)
      return
    if isinstance(expr, ast.NamedExpr):
      _scan_expr(expr.value, comp_locals)
      _add_target_names(expr.target, definitely_bound)
      return
    if isinstance(expr, ast.Name) and isinstance(expr.ctx, ast.Load):
      if (
          expr.id in module_bound
          and expr.id not in definitely_bound
          and expr.id not in comp_locals
      ):
        _record(int(getattr(expr, "lineno", 1)), expr.id)
      return
    for child in ast.iter_child_nodes(expr):
      _scan_expr(child, comp_locals)

  for stmt in tree.body:
    if isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass)):
      continue
    if isinstance(stmt, (ast.Import, ast.ImportFrom)):
      _add_import_names(stmt, definitely_bound)
      continue
    if isinstance(stmt, ast.Assign):
      _scan_expr(stmt.value)
      for tgt in stmt.targets:
        _scan_target_containers(tgt, _scan_expr)
        _add_target_names(tgt, definitely_bound)
      continue
    if isinstance(stmt, ast.AugAssign):
      if (
          isinstance(stmt.target, ast.Name)
          and stmt.target.id in module_bound
          and stmt.target.id not in definitely_bound
      ):
        _record(int(getattr(stmt, "lineno", 1)), stmt.target.id, is_aug=True)
      else:
        _scan_target_containers(stmt.target, _scan_expr)
      _scan_expr(stmt.value)
      _add_target_names(stmt.target, definitely_bound)
      continue
    if isinstance(stmt, ast.AnnAssign):
      if stmt.value is not None:
        _scan_expr(stmt.value)
        _scan_target_containers(stmt.target, _scan_expr)
        _add_target_names(stmt.target, definitely_bound)
      continue
    if isinstance(stmt, ast.Expr):
      _scan_expr(stmt.value)
      continue
    if isinstance(stmt, ast.Assert):
      # `stmt.msg` is only evaluated when `stmt.test` is falsy.
      _scan_expr(stmt.test)
      continue
    if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
      for dec in stmt.decorator_list:
        _scan_expr(dec)
      for dval in (*stmt.args.defaults, *stmt.args.kw_defaults):
        _scan_expr(dval)
      definitely_bound.add(stmt.name)
      continue
    if isinstance(stmt, ast.ClassDef):
      for dec in stmt.decorator_list:
        _scan_expr(dec)
      for base in stmt.bases:
        _scan_expr(base)
      for kw in stmt.keywords:
        _scan_expr(kw.value)
      definitely_bound.add(stmt.name)
      continue
    if isinstance(stmt, (ast.If, ast.While)):
      _scan_expr(stmt.test)
      break
    if isinstance(stmt, (ast.For, ast.AsyncFor)):
      _scan_expr(stmt.iter)
      break
    if isinstance(stmt, (ast.With, ast.AsyncWith)):
      for item in stmt.items:
        _scan_expr(item.context_expr)
        _add_target_names(item.optional_vars, definitely_bound)
      break
    break
  return issues


def _collect_top_level_value_bindings(stmts: Sequence[ast.stmt]) -> set[str]:
  """Collects top-level non-import/non-def/non-class variable bindings."""
  return _collect_scope_bindings(stmts, value_bindings_only=True)[0]


def _has_stdout_output(tree: ast.AST) -> bool:
  """Returns True when script writes to stdout (`print(...)` or `.stdout`)."""
  for node in ast.walk(tree):
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "print"
    ):
      return True
    if isinstance(node, ast.Attribute) and node.attr == "stdout":
      return True
  return False


def _check_missing_result_assignment(
    tree: ast.Module,
    *,
    explicit_step_requested: bool = False,
) -> list[dict[str, Any]]:
  """Flags export-mode scripts that statically bind zero top-level variables."""
  if _has_dynamic_eval_or_scope_calls(tree):
    return []
  _, has_unknown_wc = _inspect_wildcard_imports(tree)
  if has_unknown_wc:
    return []
  if any(isinstance(node, ast.Global) for node in ast.walk(tree)):
    return []
  if _collect_top_level_value_bindings(tree.body):
    return []
  if not explicit_step_requested and _has_stdout_output(tree):
    return []
  return [{
      "line": 1,
      "code": "missing_result_assignment",
      "message": (
          "Export-mode script binds no top-level variable (`result`, `part`,"
          " `model`, or `with BuildPart() as p:`) so no CAD shape can be"
          " exported."
      ),
      "fix": (
          "Assign your final geometry to `result` or `part` (e.g."
          " `result = p.part` or `result = cq.Workplane('XY').box(...)`), or"
          " pass `skip_export=True` for read-only inspection scripts."
      ),
  }]


def check_python_script_preflight(
    python_code: str,
    *,
    filename: str = "<script>",
    known_globals: Collection[str] | None = None,
    check_undefined_names: bool = False,
    check_unimported_stdlib: bool = False,
    preimported_stdlib: Collection[str] = (),
    check_unbound_local: bool = True,
    check_py311_fstring_backslash: bool = False,
    check_top_level_use_before_def: bool = False,
    require_result_assignment: bool = False,
    explicit_step_requested: bool = False,
) -> list[dict[str, Any]]:
  """Runs <2 ms static Python AST checks with zero false positives.

  Args:
    python_code: Source code to inspect.
    filename: Virtual filename passed to `ast.parse` / `compile`.
    known_globals: Closed set of pre-injected globals when
      `check_undefined_names=True`.
    check_undefined_names: When True (and `known_globals` is provided), flags
      undefined `Name` loads outside `try:` blocks.
    check_unimported_stdlib: When True, flags `mod.attr` accesses for common
      stdlib modules not imported and not in `preimported_stdlib`.
    preimported_stdlib: Stdlib module names already injected by the runner.
    check_unbound_local: When True, flags guaranteed sequential
      `UnboundLocalError` reads inside function bodies.
    check_py311_fstring_backslash: When True, flags backslashes inside f-string
      expressions (`SyntaxError` on Python <= 3.11 runtimes).
    check_top_level_use_before_def: When True (and `known_globals` is provided),
      flags guaranteed sequential top-level use-before-assignment reads.
    require_result_assignment: When True (export mode), flags scripts that
      statically bind zero top-level variables (skipping dynamic scope,
      `global`, and auto-inspection `print()` scripts).
    explicit_step_requested: When True alongside `require_result_assignment`,
      still flags missing result assignment even if the script calls `print()`.

  Returns:
    List of structured issue dicts (`line`, `code`, `message`, `fix`). Empty
    list means all static checks passed.
  """
  src = python_code or ""
  if not src.strip():
    return []
  try:
    tree = ast.parse(src, filename=filename)
    compile(tree, filename, "exec")
  except SyntaxError as exc:
    line_no = int(exc.lineno or 1)
    col_no = int(exc.offset or 0)
    col_txt = f", col {col_no}" if col_no > 0 else ""
    return [{
        "line": line_no,
        "code": "syntax_error",
        "message": f"Python SyntaxError at line {line_no}{col_txt}: {exc.msg}",
        "fix": f"Fix Python syntax on line {line_no} before executing.",
    }]

  issues: list[dict[str, Any]] = []
  if check_py311_fstring_backslash:
    issues.extend(_check_py311_fstring_backslashes(src, tree))
  if check_unbound_local and len(issues) < _MAX_ISSUES:
    issues.extend(_check_lexical_unbound_locals(tree))
  if check_top_level_use_before_def and len(issues) < _MAX_ISSUES:
    issues.extend(
        _check_module_level_use_before_def(tree, known_globals=known_globals)
    )
  if (check_undefined_names or check_unimported_stdlib) and len(
      issues
  ) < _MAX_ISSUES:
    issues.extend(
        _check_undefined_and_stdlib_names(
            tree,
            known_globals=known_globals,
            check_undefined_names=check_undefined_names,
            check_unimported_stdlib=check_unimported_stdlib,
            preimported_stdlib=preimported_stdlib,
        )
    )
  if require_result_assignment and len(issues) < _MAX_ISSUES:
    issues.extend(
        _check_missing_result_assignment(
            tree, explicit_step_requested=explicit_step_requested
        )
    )
  return issues[:_MAX_ISSUES]


def format_preflight_failure(
    issues: Sequence[Mapping[str, Any]],
    *,
    tool_name: str,
    target_label: str = "",
) -> dict[str, Any]:
  """Formats preflight issues into a non-error MCP preflight check payload."""
  first_code = (
      str(issues[0].get("code") or "preflight_lint_failed")
      if issues
      else "preflight_lint_failed"
  )
  lines = [
      (
          f"- Line {int(it.get('line') or 1)} [{it.get('code', 'preflight')}]:"
          f" {it.get('message', '')} Fix: {it.get('fix', '')}"
      )
      for it in issues
  ]
  scope_lbl = f" ({target_label})" if target_label else ""
  remediation = [str(it.get("fix") or "") for it in issues if it.get("fix")]
  if len(remediation) == 1:
    rem_value: str | list[str] = remediation[0]
  elif remediation:
    rem_value = remediation
  else:
    rem_value = f"Fix the flagged issue(s) and retry `{tool_name}`."
  return {
      "status": "preflight_check_failed",
      "ok": True,
      "executed": False,
      "check_passed": False,
      "preflight_lint_failed": True,
      "tool": tool_name,
      "error_code": first_code,
      "preflight_issues": [dict(it) for it in issues],
      "error": (
          f"Fast preflight check for `{tool_name}`{scope_lbl} caught"
          f" {len(issues)} issue(s) before dispatch:\n"
          + "\n".join(lines)
      ),
      "remediation": rem_value,
  }


def format_preflight_ok(
    *,
    tool_name: str,
    target_label: str = "",
    hints: Sequence[str] = (),
) -> dict[str, Any]:
  """Builds a fast `check_only=True` success payload without CAD dispatch."""
  out: dict[str, Any] = {
      "status": "ok",
      "ok": True,
      "executed": False,
      "check_passed": True,
      "check_only": True,
      "tool": tool_name,
      "preflight_issues": [],
  }
  if target_label:
    out["target"] = target_label
  if hints:
    out["hints"] = list(hints)
  return out


_DELPHI_BLOCK_OPENERS = frozenset({
    "asm",
    "begin",
    "case",
    "class",
    "interface",
    "object",
    "record",
    "try",
})
_DELPHI_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_DELPHI_PROC_DECL_RE = re.compile(
    r"\b(?:procedure|function)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
    re.IGNORECASE,
)


def check_delphiscript_preflight(
    code: str,
    *,
    entry_proc: str = "",
) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP static syntax checks on Altium DelphiScript `.pas` code.

  Checks:
    - Unterminated single-quoted string literal (`'...'` cannot span lines).
    - Unterminated `{...}` or `(*...*)` block comments.
    - Unbalanced parentheses `(...)` or brackets `[...]`.
    - Guaranteed unbalanced `begin`/`end` counts (`begin > end` or
      `end > total possible block openers`).
    - Missing `entry_proc` `Procedure`/`Function` declaration when `entry_proc`
      is specified on non-empty custom script code.

  Args:
    code: Custom DelphiScript `.pas` source text.
    entry_proc: Optional expected entry procedure name.

  Returns:
    List of structured preflight issue dicts (`line`, `code`, `message`, `fix`).
  """
  src = code or ""
  if not src.strip():
    return []

  issues: list[dict[str, Any]] = []
  n = len(src)
  i = 0
  line = 1
  stripped_chars: list[str] = []
  delim_stack: list[tuple[str, int]] = []
  closing_map = {")": "(", "]": "["}

  while i < n and len(issues) < _MAX_ISSUES:
    ch = src[i]
    if ch == "\n":
      line += 1
      stripped_chars.append("\n")
      i += 1
      continue
    # Line comment: // ...
    if ch == "/" and i + 1 < n and src[i + 1] == "/":
      while i < n and src[i] != "\n":
        i += 1
      stripped_chars.append(" ")
      continue
    # Brace block comment: { ... }
    if ch == "{":
      start_line = line
      i += 1
      closed = False
      while i < n:
        if src[i] == "\n":
          line += 1
          stripped_chars.append("\n")
        elif src[i] == "}":
          closed = True
          i += 1
          break
        i += 1
      if not closed:
        issues.append({
            "line": start_line,
            "code": "delphiscript_unterminated_comment",
            "message": (
                "Unterminated `{ ... }` block comment starting at line"
                f" {start_line}."
            ),
            "fix": "Close the `{ ... }` comment with `}` before executing.",
        })
        return issues[:_MAX_ISSUES]
      stripped_chars.append(" ")
      continue
    # Paren-star block comment: (* ... *)
    if ch == "(" and i + 1 < n and src[i + 1] == "*":
      start_line = line
      i += 2
      closed = False
      while i < n:
        if src[i] == "\n":
          line += 1
          stripped_chars.append("\n")
          i += 1
          continue
        if src[i] == "*" and i + 1 < n and src[i + 1] == ")":
          closed = True
          i += 2
          break
        i += 1
      if not closed:
        issues.append({
            "line": start_line,
            "code": "delphiscript_unterminated_comment",
            "message": (
                "Unterminated `(* ... *)` block comment starting at line"
                f" {start_line}."
            ),
            "fix": "Close the `(* ... *)` comment with `*)` before executing.",
        })
        return issues[:_MAX_ISSUES]
      stripped_chars.append(" ")
      continue
    # Single-quoted Pascal string: '...' with '' escape (cannot span newlines)
    if ch == "'":
      start_line = line
      i += 1
      closed = False
      while i < n and src[i] != "\n":
        if src[i] == "'":
          if i + 1 < n and src[i + 1] == "'":
            i += 2
            continue
          closed = True
          i += 1
          break
        i += 1
      if not closed:
        issues.append({
            "line": start_line,
            "code": "delphiscript_unterminated_string",
            "message": (
                "Unterminated single-quoted DelphiScript string on line"
                f" {start_line}."
            ),
            "fix": (
                f"Close the `'...'` string literal on line {start_line} (escape"
                " literal apostrophes as `''`)."
            ),
        })
        if len(issues) >= _MAX_ISSUES:
          break
      stripped_chars.append(" ")
      continue
    if ch in ("(", "["):
      delim_stack.append((ch, line))
    elif ch in (")", "]"):
      want = closing_map[ch]
      if not delim_stack or delim_stack[-1][0] != want:
        issues.append({
            "line": line,
            "code": "delphiscript_unbalanced_delimiters",
            "message": (
                f"Unmatched closing `{ch}` on line {line} in DelphiScript."
            ),
            "fix": (
                f"Check matching `{want}...{ch}` delimiters around line {line}."
            ),
        })
      else:
        delim_stack.pop()
    stripped_chars.append(ch)
    i += 1

  if delim_stack and len(issues) < _MAX_ISSUES:
    open_ch, open_line = delim_stack[-1]
    issues.append({
        "line": open_line,
        "code": "delphiscript_unbalanced_delimiters",
        "message": (
            f"Unclosed `{open_ch}` opened on line {open_line} in DelphiScript."
        ),
        "fix": f"Close `{open_ch}` opened on line {open_line}.",
    })

  stripped = "".join(stripped_chars)
  begin_count = 0
  opener_count = 0
  end_count = 0
  last_begin_line = 1
  last_end_line = 1
  cur_line = 1
  for raw_line in stripped.splitlines():
    for tok in _DELPHI_IDENT_RE.findall(raw_line):
      low = tok.lower()
      if low == "begin":
        begin_count += 1
        opener_count += 1
        last_begin_line = cur_line
      elif low in _DELPHI_BLOCK_OPENERS:
        opener_count += 1
      elif low == "end":
        end_count += 1
        last_end_line = cur_line
    cur_line += 1

  if begin_count > end_count and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": last_begin_line,
        "code": "delphiscript_missing_end",
        "message": (
            f"DelphiScript has {begin_count} `Begin` block(s) but only"
            f" {end_count} `End` terminator(s)."
        ),
        "fix": "Add the missing `End;` statement(s) to close every `Begin`.",
    })
  elif end_count > opener_count and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": last_end_line,
        "code": "delphiscript_extra_end",
        "message": (
            f"DelphiScript has {end_count} `End` terminator(s) for only"
            f" {opener_count} block opener(s)."
        ),
        "fix": (
            f"Remove the stray `End` around line {last_end_line} or add its"
            " matching `Begin`."
        ),
    })

  want_entry = (entry_proc or "").strip()
  if want_entry and len(issues) < _MAX_ISSUES:
    declared = _DELPHI_PROC_DECL_RE.findall(stripped)
    declared_low = {d.lower() for d in declared}
    if want_entry.lower() not in declared_low:
      found_hint = (
          f" Found procedure(s): {', '.join(declared[:6])}."
          if declared
          else " No `Procedure`/`Function` declaration was found."
      )
      issues.append({
          "line": 1,
          "code": "delphiscript_missing_entry_proc",
          "message": (
              f"Entry procedure `{want_entry}` is not declared in"
              f" `delphiscript_code`.{found_hint}"
          ),
          "fix": (
              f"Define `Procedure {want_entry};` in `delphiscript_code` or set"
              " `delphiscript_entry` to match an existing procedure name."
          ),
      })

  return issues[:_MAX_ISSUES]


def check_autocad_script_preflight(
    script_commands: str,
) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP syntax checks on AutoCAD `.scr` / inline AutoLISP text.

  Checks:
    - NUL bytes in script text.
    - Unterminated double-quoted strings `"..."` on non-comment lines.
    - Unbalanced parentheses on AutoLISP forms (lines starting with `(` and any
      multi-line AutoLISP continuation), intentionally ignoring plain command
      annotation text so CAD notes like `50mm (typ)` never trigger false
      positives.

  Args:
    script_commands: AutoCAD `.scr` script text.

  Returns:
    List of structured preflight issue dicts (`line`, `code`, `message`, `fix`).
  """
  src = script_commands or ""
  if not src.strip():
    return []

  issues: list[dict[str, Any]] = []
  if "\x00" in src:
    issues.append({
        "line": 1,
        "code": "autocad_nul_byte",
        "message": "AutoCAD script contains a NUL byte (`\\x00`).",
        "fix": "Remove binary/NUL bytes from `script_commands`.",
    })
    return issues

  lisp_depth = 0
  lisp_open_line = 1
  for lineno, raw_line in enumerate(src.splitlines(), start=1):
    if len(issues) >= _MAX_ISSUES:
      break
    s = raw_line.lstrip()
    if not s or s.startswith(";"):
      continue
    in_lisp = lisp_depth > 0 or s.startswith("(")
    in_str = False
    escaped = False
    for ch in raw_line:
      if in_str:
        if escaped:
          escaped = False
        elif ch == "\\":
          escaped = True
        elif ch == '"':
          in_str = False
        continue
      if ch == ";":
        break
      if ch == '"':
        in_str = True
        continue
      if in_lisp:
        if ch == "(":
          if lisp_depth == 0:
            lisp_open_line = lineno
          lisp_depth += 1
        elif ch == ")":
          if lisp_depth == 0:
            issues.append({
                "line": lineno,
                "code": "autocad_unbalanced_parens",
                "message": (
                    f"Unmatched closing `)` in AutoLISP form on line {lineno}."
                ),
                "fix": (
                    f"Balance `(...)` in AutoLISP expression on line {lineno}."
                ),
            })
            break
          lisp_depth -= 1
    if in_str:
      issues.append({
          "line": lineno,
          "code": "autocad_unterminated_string",
          "message": (
              f"Unterminated double-quoted string on line {lineno} of AutoCAD"
              " script."
          ),
          "fix": f'Close the `"..."` string literal on line {lineno}.',
      })

  if lisp_depth > 0 and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": lisp_open_line,
        "code": "autocad_unbalanced_parens",
        "message": (
            f"Unclosed AutoLISP `(` opened on line {lisp_open_line}"
            f" ({lisp_depth} unclosed paren(s))."
        ),
        "fix": (
            f"Add {lisp_depth} closing `)` to complete the AutoLISP form"
            f" opened on line {lisp_open_line}."
        ),
    })

  return issues[:_MAX_ISSUES]


_SPICE_SI_SUFFIX: dict[str, float] = {
    "f": 1e-15,
    "p": 1e-12,
    "n": 1e-9,
    "u": 1e-6,
    "m": 1e-3,
    "k": 1e3,
    "meg": 1e6,
    "g": 1e9,
    "t": 1e12,
}
_SPICE_NUM_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(meg|[fpnumkgt])?",
    re.IGNORECASE,
)
_SPICE_ANALYSIS_CARDS = frozenset({
    ".ac",
    ".dc",
    ".disto",
    ".noise",
    ".op",
    ".pss",
    ".pz",
    ".sens",
    ".sp",
    ".tf",
    ".tran",
})
_SPICE_GND_RE = re.compile(r"(?:^|\s)(?:0|gnd)(?:\s|$)", re.IGNORECASE)
_SPICE_MAX_TRAN_RATIO = 1e7


def _parse_spice_number(token: str) -> float | None:
  """Parses a literal SPICE number with optional SI suffix, or returns None."""
  m = _SPICE_NUM_RE.match((token or "").strip())
  if not m:
    return None
  try:
    val = float(m.group(1))
  except ValueError:
    return None
  suf = (m.group(2) or "").lower()
  if suf:
    val *= _SPICE_SI_SUFFIX.get(suf, 1.0)
  return val


def check_spice_netlist_preflight(netlist: str) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP static checks on an Ngspice/SPICE netlist.

  Checks:
    - Empty netlist or NUL bytes.
    - Balanced `.subckt` / `.ends` and `.control` / `.endc` blocks.
    - Missing ground reference (`0` or `gnd`) when components exist and no
      `.include` / `.lib` file is referenced.
    - Missing analysis card (`.tran`, `.ac`, `.dc`, `.op`, `.tf`, `.noise`,
      `.pz`, etc.) when no `.control` or `.include`/`.lib` block is present.
    - Runaway `.tran` step ratio (`tstop / tstep > 1e7`) on literal numeric
      arguments, which would otherwise stall Ngspice until timeout.

  Note: Does NOT require `.end` because `ngspice_run_simulation` automatically
  appends `.end` when omitted.

  Args:
    netlist: SPICE netlist source text.

  Returns:
    List of structured preflight issue dicts (`line`, `code`, `message`, `fix`).
  """
  src = netlist or ""
  if not src.strip():
    return [{
        "line": 1,
        "code": "spice_empty_netlist",
        "message": "SPICE netlist is empty.",
        "fix": "Provide a non-empty SPICE circuit netlist in `netlist_cir`.",
    }]
  if "\x00" in src:
    return [{
        "line": 1,
        "code": "spice_nul_byte",
        "message": "SPICE netlist contains a NUL byte (`\\x00`).",
        "fix": "Remove binary/NUL bytes from `netlist_cir`.",
    }]

  issues: list[dict[str, Any]] = []
  raw_lines = src.splitlines()
  subckt_stack: list[int] = []
  control_stack: list[int] = []
  has_include_or_lib = False
  has_analysis = False
  has_control = False
  has_component = False
  has_ground = False

  # Line 1 in SPICE is the title line unless it starts with a dot directive.
  for idx, raw_line in enumerate(raw_lines):
    lineno = idx + 1
    if len(issues) >= _MAX_ISSUES:
      break
    # Strip inline `;` comments (SPICE/Ngspice comment delimiter).
    code_part = raw_line.split(";", 1)[0].strip()
    if not code_part or code_part.startswith("*"):
      continue
    if idx == 0 and not code_part.startswith("."):
      # Standard SPICE title card.
      continue
    tokens = code_part.split()
    if not tokens:
      continue
    head = tokens[0].lower()
    if head in (".include", ".inc", ".lib"):
      has_include_or_lib = True
    elif head == ".subckt":
      subckt_stack.append(lineno)
    elif head == ".ends":
      if not subckt_stack:
        issues.append({
            "line": lineno,
            "code": "spice_unbalanced_subckt",
            "message": (
                f"Stray `.ends` on line {lineno} without open `.subckt`."
            ),
            "fix": f"Remove stray `.ends` on line {lineno} or add `.subckt`.",
        })
      else:
        subckt_stack.pop()
    elif head == ".control":
      has_control = True
      control_stack.append(lineno)
    elif head == ".endc":
      if not control_stack:
        issues.append({
            "line": lineno,
            "code": "spice_unbalanced_control",
            "message": (
                f"Stray `.endc` on line {lineno} without open `.control`."
            ),
            "fix": f"Remove stray `.endc` on line {lineno} or add `.control`.",
        })
      else:
        control_stack.pop()
    elif head in _SPICE_ANALYSIS_CARDS:
      has_analysis = True
      if head == ".tran" and len(tokens) >= 3:
        tstep = _parse_spice_number(tokens[1])
        tstop = _parse_spice_number(tokens[2])
        if (
            tstep is not None
            and tstop is not None
            and tstep > 0.0
            and tstop > 0.0
            and (tstop / tstep) > _SPICE_MAX_TRAN_RATIO
        ):
          ratio = tstop / tstep
          issues.append({
              "line": lineno,
              "code": "spice_runaway_tran_ratio",
              "message": (
                  f"`.tran` step ratio on line {lineno} is {ratio:.2e}"
                  f" (`tstop/tstep > {_SPICE_MAX_TRAN_RATIO:.0e}`), which will"
                  " likely hang Ngspice past timeout."
              ),
              "fix": (
                  "Increase `tstep` or shorten `tstop` (or pass `uic` / larger"
                  " step) so `tstop / tstep <= 1e7`."
              ),
          })
    elif not head.startswith(".") and not head.startswith("+"):
      if not control_stack and not subckt_stack:
        has_component = True
    if not control_stack and _SPICE_GND_RE.search(" " + code_part + " "):
      has_ground = True

  if subckt_stack and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": subckt_stack[-1],
        "code": "spice_unbalanced_subckt",
        "message": (
            f"Unclosed `.subckt` started on line {subckt_stack[-1]} (missing"
            " `.ends`)."
        ),
        "fix": "Close every `.subckt` block with `.ends`.",
    })
  if control_stack and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": control_stack[-1],
        "code": "spice_unbalanced_control",
        "message": (
            f"Unclosed `.control` started on line {control_stack[-1]} (missing"
            " `.endc`)."
        ),
        "fix": "Close every `.control` block with `.endc`.",
    })
  if (
      has_component
      and not has_ground
      and not has_include_or_lib
      and len(issues) < _MAX_ISSUES
  ):
    issues.append({
        "line": 1,
        "code": "spice_missing_ground_node",
        "message": (
            "SPICE netlist has circuit elements but no ground reference node"
            " (`0` or `GND`)."
        ),
        "fix": (
            "Connect your circuit reference node to `0` (SPICE ground) before"
            " simulating."
        ),
    })
  if (
      has_component
      and not has_analysis
      and not has_control
      and not has_include_or_lib
      and len(issues) < _MAX_ISSUES
  ):
    issues.append({
        "line": 1,
        "code": "spice_missing_analysis_card",
        "message": (
            "SPICE netlist has no analysis card (e.g. `.op`, `.dc`, `.ac`,"
            " `.tran`) or `.control` block."
        ),
        "fix": (
            "Add an analysis directive such as `.op`, `.dc ...`, `.ac ...`, or"
            " `.tran ...` before simulating."
        ),
    })

  return issues[:_MAX_ISSUES]


def _check_c_like_delimiters_preflight(
    src: str,
    *,
    prefix: str,
    lang_label: str,
) -> list[dict[str, Any]]:
  """Checks C-like comments, double-quoted strings, and `()[]{}` balance."""
  if not src.strip():
    return []
  if "\x00" in src:
    return [{
        "line": 1,
        "code": f"{prefix}_nul_byte",
        "message": f"{lang_label} source contains a NUL byte (`\\x00`).",
        "fix": f"Remove binary/NUL bytes from {lang_label} source.",
    }]

  issues: list[dict[str, Any]] = []
  n = len(src)
  i = 0
  line = 1
  stack: list[tuple[str, int]] = []
  close_to_open = {")": "(", "]": "[", "}": "{"}

  while i < n and len(issues) < _MAX_ISSUES:
    ch = src[i]
    if ch == "\n":
      line += 1
      i += 1
      continue
    if ch == "/" and i + 1 < n and src[i + 1] == "/":
      while i < n and src[i] != "\n":
        i += 1
      continue
    if ch == "/" and i + 1 < n and src[i + 1] == "*":
      start_line = line
      i += 2
      closed = False
      while i < n:
        if src[i] == "\n":
          line += 1
          i += 1
          continue
        if src[i] == "*" and i + 1 < n and src[i + 1] == "/":
          closed = True
          i += 2
          break
        i += 1
      if not closed:
        issues.append({
            "line": start_line,
            "code": f"{prefix}_unterminated_comment",
            "message": (
                "Unterminated `/* ... */` comment starting on line"
                f" {start_line} in {lang_label}."
            ),
            "fix": (
                f"Close the `/* ... */` comment opened on line {start_line}."
            ),
        })
        return issues[:_MAX_ISSUES]
      continue
    if ch == '"':
      start_line = line
      i += 1
      closed = False
      escaped = False
      while i < n:
        c2 = src[i]
        if c2 == "\n":
          line += 1
          if prefix == "featurescript":
            # FeatureScript allows multiline strings; keep scanning.
            escaped = False
            i += 1
            continue
          break
        if escaped:
          escaped = False
        elif c2 == "\\":
          escaped = True
        elif c2 == '"':
          closed = True
          i += 1
          break
        i += 1
      if not closed:
        issues.append({
            "line": start_line,
            "code": f"{prefix}_unterminated_string",
            "message": (
                f"Unterminated string literal starting on line {start_line} in"
                f" {lang_label}."
            ),
            "fix": f'Close the `"..."` string literal on line {start_line}.',
        })
        if prefix == "featurescript":
          return issues[:_MAX_ISSUES]
      continue
    if ch in ("(", "[", "{"):
      stack.append((ch, line))
    elif ch in (")", "]", "}"):
      want = close_to_open[ch]
      if not stack or stack[-1][0] != want:
        issues.append({
            "line": line,
            "code": f"{prefix}_unbalanced_delimiters",
            "message": (
                f"Unmatched closing `{ch}` on line {line} in {lang_label}."
            ),
            "fix": (
                f"Check matching `{want}...{ch}` delimiters around line {line}."
            ),
        })
      else:
        stack.pop()
    i += 1

  if stack and len(issues) < _MAX_ISSUES:
    open_ch, open_line = stack[-1]
    issues.append({
        "line": open_line,
        "code": f"{prefix}_unbalanced_delimiters",
        "message": (
            f"Unclosed `{open_ch}` opened on line {open_line} in {lang_label}."
        ),
        "fix": f"Close `{open_ch}` opened on line {open_line}.",
    })
  return issues[:_MAX_ISSUES]


def check_openscad_preflight(scad_code: str) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP syntax checks on OpenSCAD `.scad` source."""
  return _check_c_like_delimiters_preflight(
      scad_code or "", prefix="openscad", lang_label="OpenSCAD"
  )


_FS_HEADER_RE = re.compile(r"^\s*FeatureScript\s+\d+\s*;", re.MULTILINE)


def check_featurescript_preflight(
    script: str,
    *,
    require_header: bool = False,
) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP syntax checks on Onshape FeatureScript code."""
  src = script or ""
  if not src.strip():
    return []
  issues = _check_c_like_delimiters_preflight(
      src, prefix="featurescript", lang_label="FeatureScript"
  )
  if require_header and not issues and not _FS_HEADER_RE.search(src):
    issues.append({
        "line": 1,
        "code": "featurescript_missing_header",
        "message": (
            "Feature Studio source is missing the required"
            " `FeatureScript <version>;` header."
        ),
        "fix": (
            "Start the Feature Studio with `FeatureScript 2433;` (or the"
            " target Onshape std version header) before `import(...)`."
        ),
    })
  return issues[:_MAX_ISSUES]


def check_inp_deck_preflight(
    inp_text: str,
    *,
    solver_label: str = "FEA",
) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP structural checks on Abaqus/CalculiX `.inp` decks."""
  src = inp_text or ""
  if not src.strip():
    return []
  if "\x00" in src:
    return [{
        "line": 1,
        "code": "inp_nul_byte",
        "message": f"{solver_label} `.inp` deck contains a NUL byte.",
        "fix": "Provide a valid ASCII/UTF-8 `.inp` deck.",
    }]
  issues: list[dict[str, Any]] = []
  step_open_line: int | None = None
  has_include = False
  for lineno, raw_line in enumerate(src.splitlines(), start=1):
    if len(issues) >= _MAX_ISSUES:
      break
    s = raw_line.strip()
    if not s or s.startswith("**"):
      continue
    if not s.startswith("*"):
      continue
    kw = s.split(",", 1)[0].strip().upper()
    kw_norm = " ".join(kw.split())
    if kw_norm == "*INCLUDE":
      has_include = True
      continue
    if kw_norm == "*STEP":
      if step_open_line is not None:
        issues.append({
            "line": lineno,
            "code": "inp_unbalanced_step",
            "message": (
                f"Nested `*STEP` on line {lineno} while `*STEP` from line"
                f" {step_open_line} is still open in {solver_label} deck."
            ),
            "fix": "Close the previous `*STEP` with `*END STEP` first.",
        })
      step_open_line = lineno
    elif kw_norm == "*END STEP":
      if step_open_line is not None:
        step_open_line = None
  if has_include:
    return []
  if step_open_line is not None and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": step_open_line,
        "code": "inp_missing_end_step",
        "message": (
            f"Unclosed `*STEP` started on line {step_open_line} (missing"
            f" `*END STEP`) in {solver_label} deck."
        ),
        "fix": "Append `*END STEP` to close the analysis step.",
    })
  return issues[:_MAX_ISSUES]


_MATLAB_NON_FN_OPENERS = frozenset({
    "arguments",
    "classdef",
    "enumeration",
    "events",
    "for",
    "if",
    "methods",
    "parfor",
    "properties",
    "spmd",
    "switch",
    "try",
    "while",
})
_MATLAB_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def check_matlab_preflight(script_code: str) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP static syntax checks on MATLAB `.m` scripts.

  Distinguishes matrix transpose (`A'`, `x.'`, `(a+b)'`) from single-quoted
  char vectors (`'text'`) and ignores `end` indexing inside `()[]{}` so valid
  MATLAB expressions never trigger false positives.

  Args:
    script_code: MATLAB script source text.

  Returns:
    List of structured preflight issue dicts (`line`, `code`, `message`, `fix`).
  """
  src = script_code or ""
  if not src.strip():
    return []
  if "\x00" in src:
    return [{
        "line": 1,
        "code": "matlab_nul_byte",
        "message": "MATLAB script contains a NUL byte (`\\x00`).",
        "fix": "Remove binary/NUL bytes from `script_code`.",
    }]

  issues: list[dict[str, Any]] = []
  lines = src.splitlines()
  in_block_comment = False
  block_comment_line = 1
  delim_stack: list[tuple[str, int]] = []
  close_to_open = {")": "(", "]": "[", "}": "{"}
  non_fn_openers = 0
  fn_openers = 0
  block_ends = 0
  last_opener_line = 1
  last_end_line = 1

  for lineno, raw_line in enumerate(lines, start=1):
    if len(issues) >= _MAX_ISSUES:
      break
    stripped_line = raw_line.strip()
    if in_block_comment:
      if stripped_line == "%}":
        in_block_comment = False
      continue
    if stripped_line == "%{":
      in_block_comment = True
      block_comment_line = lineno
      continue

    top_level_chars: list[str] = []
    i = 0
    ln = len(raw_line)
    prev_sig = ""
    while i < ln:
      ch = raw_line[i]
      if ch == "%":
        break
      if ch == '"':
        i += 1
        closed = False
        while i < ln:
          if raw_line[i] == '"':
            if i + 1 < ln and raw_line[i + 1] == '"':
              i += 2
              continue
            closed = True
            i += 1
            break
          i += 1
        if not closed:
          issues.append({
              "line": lineno,
              "code": "matlab_unterminated_string",
              "message": (
                  f"Unterminated double-quoted MATLAB string on line {lineno}."
              ),
              "fix": f'Close the `"..."` string literal on line {lineno}.',
          })
          break
        prev_sig = '"'
        if not delim_stack:
          top_level_chars.append(" ")
        continue
      if ch == "'":
        # Transpose follows identifier, digit, closing delimiter, or `.` (`.').
        is_transpose = bool(
            prev_sig
            and (prev_sig.isalnum() or prev_sig in ("_", ")", "]", "}", "."))
        )
        if is_transpose:
          prev_sig = "'"
          i += 1
          continue
        i += 1
        closed = False
        while i < ln:
          if raw_line[i] == "'":
            if i + 1 < ln and raw_line[i + 1] == "'":
              i += 2
              continue
            closed = True
            i += 1
            break
          i += 1
        if not closed:
          issues.append({
              "line": lineno,
              "code": "matlab_unterminated_string",
              "message": (
                  "Unterminated single-quoted MATLAB char literal on line"
                  f" {lineno}."
              ),
              "fix": f"Close the `'...'` literal on line {lineno}.",
          })
          break
        prev_sig = "'"
        if not delim_stack:
          top_level_chars.append(" ")
        continue

      if ch in ("(", "[", "{"):
        delim_stack.append((ch, lineno))
        prev_sig = ch
        i += 1
        continue
      if ch in (")", "]", "}"):
        want = close_to_open[ch]
        if not delim_stack or delim_stack[-1][0] != want:
          issues.append({
              "line": lineno,
              "code": "matlab_unbalanced_delimiters",
              "message": (
                  f"Unmatched closing `{ch}` on line {lineno} in MATLAB."
              ),
              "fix": (
                  f"Balance `{want}...{ch}` delimiters around line {lineno}."
              ),
          })
        else:
          delim_stack.pop()
        prev_sig = ch
        i += 1
        continue

      if not delim_stack:
        top_level_chars.append(ch)
      if not ch.isspace():
        prev_sig = ch
      i += 1

    # Count block openers / closers only outside ()[]{} so `A(1:end)` is safe.
    top_text = "".join(top_level_chars)
    for tok in _MATLAB_IDENT_RE.findall(top_text):
      if tok == "function":
        fn_openers += 1
      elif tok in _MATLAB_NON_FN_OPENERS:
        non_fn_openers += 1
        last_opener_line = lineno
      elif tok == "end":
        block_ends += 1
        last_end_line = lineno

  if in_block_comment and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": block_comment_line,
        "code": "matlab_unterminated_comment",
        "message": (
            "Unterminated `%{ ... %}` block comment started on line"
            f" {block_comment_line}."
        ),
        "fix": "Close the block comment with `%}` on its own line.",
    })
  if delim_stack and len(issues) < _MAX_ISSUES:
    open_ch, open_line = delim_stack[-1]
    issues.append({
        "line": open_line,
        "code": "matlab_unbalanced_delimiters",
        "message": (
            f"Unclosed `{open_ch}` opened on line {open_line} in MATLAB script."
        ),
        "fix": f"Close `{open_ch}` opened on line {open_line}.",
    })
  if not delim_stack and len(issues) < _MAX_ISSUES:
    if non_fn_openers > block_ends:
      issues.append({
          "line": last_opener_line,
          "code": "matlab_missing_end",
          "message": (
              f"MATLAB script has {non_fn_openers} control/class block(s)"
              f" requiring `end`, but only {block_ends} `end` statement(s)."
          ),
          "fix": "Add the missing `end` terminator(s) before running MATLAB.",
      })
    elif block_ends > (non_fn_openers + fn_openers):
      issues.append({
          "line": last_end_line,
          "code": "matlab_extra_end",
          "message": (
              f"MATLAB script has {block_ends} `end` statement(s) for only"
              f" {non_fn_openers + fn_openers} block opener(s)."
          ),
          "fix": f"Remove stray `end` around line {last_end_line}.",
      })
  return issues[:_MAX_ISSUES]


def check_apdl_preflight(script_text: str) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP structural checks on Ansys MAPDL APDL scripts."""
  src = script_text or ""
  if not src.strip():
    return []
  if "\x00" in src:
    return [{
        "line": 1,
        "code": "apdl_nul_byte",
        "message": "Ansys APDL script contains a NUL byte (`\\x00`).",
        "fix": "Remove binary/NUL bytes from `script_or_journal`.",
    }]
  issues: list[dict[str, Any]] = []
  do_stack: list[int] = []
  if_stack: list[int] = []
  for lineno, raw_line in enumerate(src.splitlines(), start=1):
    if len(issues) >= _MAX_ISSUES:
      break
    # Strip APDL comments starting with `!` outside single-quoted strings.
    in_sq = False
    code_chars: list[str] = []
    for ch in raw_line:
      if ch == "'":
        in_sq = not in_sq
        code_chars.append(ch)
      elif ch == "!" and not in_sq:
        break
      else:
        code_chars.append(ch)
    if in_sq:
      issues.append({
          "line": lineno,
          "code": "apdl_unterminated_string",
          "message": (
              f"Unterminated single-quoted APDL string on line {lineno}."
          ),
          "fix": f"Close the `'...'` string on line {lineno}.",
      })
      continue
    s = "".join(code_chars).strip()
    if not s:
      continue
    parts = [p.strip().upper() for p in s.split(",")]
    head = parts[0]
    if head in ("*DO", "*DOWHILE"):
      do_stack.append(lineno)
    elif head == "*ENDDO":
      if not do_stack:
        issues.append({
            "line": lineno,
            "code": "apdl_unbalanced_do",
            "message": f"Stray `*ENDDO` on line {lineno} without `*DO`.",
            "fix": f"Remove stray `*ENDDO` on line {lineno} or add `*DO`.",
        })
      else:
        do_stack.pop()
    elif head == "*IF" and any(p == "THEN" for p in parts[1:]):
      if_stack.append(lineno)
    elif head == "*ENDIF":
      if not if_stack:
        issues.append({
            "line": lineno,
            "code": "apdl_unbalanced_if",
            "message": (
                f"Stray `*ENDIF` on line {lineno} without `*IF,...,THEN`."
            ),
            "fix": f"Remove stray `*ENDIF` on line {lineno}.",
        })
      else:
        if_stack.pop()
  if do_stack and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": do_stack[-1],
        "code": "apdl_unbalanced_do",
        "message": (
            f"Unclosed `*DO` loop started on line {do_stack[-1]} (missing"
            " `*ENDDO`)."
        ),
        "fix": "Close every `*DO` / `*DOWHILE` block with `*ENDDO`.",
    })
  if if_stack and len(issues) < _MAX_ISSUES:
    issues.append({
        "line": if_stack[-1],
        "code": "apdl_unbalanced_if",
        "message": (
            f"Unclosed `*IF,...,THEN` block started on line {if_stack[-1]}"
            " (missing `*ENDIF`)."
        ),
        "fix": "Close every `*IF,...,THEN` block with `*ENDIF`.",
    })
  return issues[:_MAX_ISSUES]


_FLUENT_WRONG_LANG_PYTHON_RE = re.compile(
    r"^\s*(?:import\s+[A-Za-z_][\w.]*|from\s+[A-Za-z_][\w.]*\s+import\s+|def\s+[A-Za-z_]\w*\s*\()",
)
_FLUENT_WRONG_LANG_APDL_RE = re.compile(
    r"^\s*(?:/PREP7|/SOLU|/POST1|/POST26|FINISH\s*$|ET,|MP,\s*EX,)\b",
    re.IGNORECASE,
)


def check_fluent_journal_preflight(script_text: str) -> list[dict[str, Any]]:
  """Runs <1 ms zero-FP static checks on Ansys Fluent TUI/Scheme journals."""
  src = script_text or ""
  if not src.strip():
    return []
  if "\x00" in src:
    return [{
        "line": 1,
        "code": "fluent_nul_byte",
        "message": "Ansys Fluent journal contains a NUL byte (`\\x00`).",
        "fix": "Remove binary/NUL bytes from `script_or_journal`.",
    }]
  issues: list[dict[str, Any]] = []
  paren_stack: list[int] = []
  for lineno, raw_line in enumerate(src.splitlines(), start=1):
    if len(issues) >= _MAX_ISSUES:
      break
    stripped_line = raw_line.strip()
    if not stripped_line or stripped_line.startswith(";"):
      continue
    if _FLUENT_WRONG_LANG_PYTHON_RE.match(raw_line):
      issues.append({
          "line": lineno,
          "code": "fluent_python_in_tui",
          "message": (
              f"Line {lineno} looks like Python (`{stripped_line[:60]}`),"
              " whereas `solver='fluent'` expects Fluent TUI or Scheme journal"
              " commands (use `solver='workbench'` for Python journals)."
          ),
          "fix": (
              "Convert `script_or_journal` to Fluent TUI commands (e.g."
              " `/file/read-case`, `/solve/iterate`) or use"
              " `solver='workbench'` for Workbench Python."
          ),
      })
      continue
    if _FLUENT_WRONG_LANG_APDL_RE.match(raw_line):
      issues.append({
          "line": lineno,
          "code": "fluent_apdl_in_tui",
          "message": (
              f"Line {lineno} looks like Ansys MAPDL APDL"
              f" (`{stripped_line[:60]}`), not a Fluent TUI journal."
          ),
          "fix": "Switch to `solver='mechanical'` for MAPDL APDL scripts.",
      })
      continue
    in_dq = False
    escaped = False
    for ch in raw_line:
      if in_dq:
        if escaped:
          escaped = False
        elif ch == "\\":
          escaped = True
        elif ch == '"':
          in_dq = False
        continue
      if ch == ";":
        break
      if ch == '"':
        in_dq = True
      elif ch == "(":
        paren_stack.append(lineno)
      elif ch == ")":
        if not paren_stack:
          issues.append({
              "line": lineno,
              "code": "fluent_unbalanced_parens",
              "message": (
                  f"Unmatched closing `)` on line {lineno} in Fluent journal"
                  " (unbalanced Scheme expressions hang batch Fluent)."
              ),
              "fix": f"Balance `(...)` around line {lineno}.",
          })
        else:
          paren_stack.pop()
    if in_dq:
      issues.append({
          "line": lineno,
          "code": "fluent_unterminated_string",
          "message": (
              f"Unterminated double-quoted string on line {lineno} in Fluent"
              " journal (unclosed quotes hang batch Fluent waiting for input)."
          ),
          "fix": f"Close the double-quoted string on line {lineno}.",
      })
  if paren_stack and len(issues) < _MAX_ISSUES:
    open_line = paren_stack[-1]
    issues.append({
        "line": open_line,
        "code": "fluent_unbalanced_parens",
        "message": (
            f"Unclosed `(` started on line {open_line} in Fluent journal"
            " (unbalanced Scheme expressions hang batch Fluent)."
        ),
        "fix": f"Close the `(` opened on line {open_line}.",
    })
  return issues[:_MAX_ISSUES]
