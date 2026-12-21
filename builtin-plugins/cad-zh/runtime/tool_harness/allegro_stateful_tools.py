"""Stateful Cadence Allegro X / OrCAD X (SPB 24.1) tool suite for GemCAD & XBox.

Provides a dedicated worker lease (`AllegroStatefulSession`) against live
`allegro.exe` sessions on Windows Cloudtops (`127.0.0.1:18786..18789`),
Windows-on-XBox VMs (`127.0.0.1:28786..28789`), or attached interactive desktop
Allegro / Artoo sessions (`:5555` / `:5556`), backed by pure native Cadence
Allegro `axl*` SKILL execution (compatible with
`//hardware/tools/artoo/client/mcp/`)
and native batch utilities (`extracta.exe`, `step_out`, `lmutil.exe`).
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping, Sequence
import concurrent.futures
import dataclasses
import importlib
import importlib.util
import json
import os
import pathlib
import re
import sys
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

# pylint: disable=g-import-not-at-top
try:
  import pwd  # type: ignore[import-not-found]
except ImportError:
  pwd = None  # type: ignore[assignment]

try:
  from absl import logging  # type: ignore[import-not-found]
except ImportError:
  import logging as std_logging

  logging = std_logging.getLogger("gemcad.allegro")  # type: ignore[assignment]
try:
  from _unused_pkg.third_party.host_sdk.sdk.py import types  # type: ignore[import-not-found]
except ImportError:
  types = None  # type: ignore[assignment]

try:
  import corp_overlay
except ImportError:
  try:
    import corp_overlay  # type: ignore[no-redef]
  except ImportError:
    corp_overlay = None  # type: ignore[assignment]

try:
  from tool_harness import daemon_http_core  # type: ignore[import-not-found]
except ImportError:
  try:
    _dhc_mod = importlib.import_module("daemon_http_core")
  except ImportError:
    _dhc_path = (
        pathlib.Path(__file__).resolve().with_name("daemon_http_core.py")
    )
    _dhc_spec = importlib.util.spec_from_file_location(
        "daemon_http_core", str(_dhc_path)
    )
    if _dhc_spec is None or _dhc_spec.loader is None:
      raise
    _dhc_mod = importlib.util.module_from_spec(_dhc_spec)
    sys.modules["daemon_http_core"] = _dhc_mod
    _dhc_spec.loader.exec_module(_dhc_mod)
  daemon_http_core = _dhc_mod  # type: ignore[assignment,no-redef]
# pylint: enable=g-import-not-at-top


def _allegro_loopback_headers(
    client_user: str = "", **extra: str
) -> dict[str, str]:
  """Returns `X-GemCAD-Token` and client headers for Allegro daemon calls."""
  hdrs = daemon_http_core.loopback_auth_headers(
      env_keys=(
          "GEMCAD_ALLEGRO_DAEMON_TOKEN",
          "GEMCAD_DAEMON_TOKEN",
          "GEMCAD_LOOPBACK_TOKEN",
      )
  )
  if client_user:
    hdrs["X-GemCad-Client-User"] = client_user
  hdrs.update(extra)
  return hdrs


def _is_external_mode() -> bool:
  if corp_overlay is not None and hasattr(corp_overlay, "is_external_mode"):
    return bool(corp_overlay.is_external_mode())
  return True


def _resolve_function_call_timeout_seconds(default: int = 3600) -> int:
  return daemon_http_core.resolve_function_call_timeout_seconds(default)


DEFAULT_BATCH_SKILL_TIMEOUT_S = 180.0
DEFAULT_BATCH_CLI_TIMEOUT_S = 240.0
DEFAULT_INSPECT_TIMEOUT_S = 120.0
DEFAULT_EXPORT_TIMEOUT_S = 240.0
DEFAULT_RPC_TIMEOUT_S = 240.0
DEFAULT_LEASE_HEALTH_TIMEOUT_S = 2.0
DEFAULT_OUTPUT_EXIT_GRACE_S = 1.5

ALLEGRO_BATCH_CLI_ALLOWLIST: dict[str, tuple[str, ...]] = {
    "spif_batch": ("spif_batch.exe", "spif_batch"),
    "route_automatic": ("route_automatic.exe", "route_automatic"),
    "router": ("router.exe", "router", "specctra.exe", "specctra"),
    "specctra": ("specctra.exe", "specctra", "router.exe", "router"),
    "allegro": ("allegro.exe", "allegro"),
    "extracta": ("extracta.exe", "extracta"),
    "dbdoctor": ("dbdoctor.exe", "dbdoctor"),
    "gloss": ("gloss.exe", "gloss"),
    "netrev": ("netrev.exe", "netrev"),
    "uprev": ("uprev.exe", "uprev"),
    "report": ("report.exe", "report"),
    "techfile": ("techfile.exe", "techfile"),
    "artwork": ("artwork.exe", "artwork"),
    "nctape": ("nctape.exe", "nctape"),
    "ncroute": ("ncroute.exe", "ncroute"),
    "batch_drc": ("batch_drc.exe", "batch_drc"),
    "idx_out": ("idx_out.exe", "idx_out"),
    "idf_out": ("idf_out.exe", "idf_out"),
    "ipc2581_out": ("ipc2581_out.exe", "ipc2581_out"),
    "odb_out": ("odb_out.exe", "odb_out"),
}
_BATCH_CLI_FORBIDDEN_CHARS_RE = re.compile(r'[/\\;|&`$><\r\n\t\s"\']|\.\.')
_BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION = (
    "Use an allowlisted Cadence SPB batch CLI from `allowed_tools`, or run"
    " native `axl*` SKILL via `allegro_execute_skill(skill_code=...)` /"
    " `allegro_export_ecad_mcad_package` instead of retrying unallowlisted"
    " executables."
)


def validate_batch_cli_tool(tool_name: str) -> dict[str, Any]:
  """Validates a requested Cadence native batch CLI against the strict allowlist."""
  raw = str(tool_name or "").strip()
  allowed = sorted(ALLEGRO_BATCH_CLI_ALLOWLIST)
  if not raw or _BATCH_CLI_FORBIDDEN_CHARS_RE.search(raw):
    return {
        "ok": False,
        "error_code": "batch_cli_not_allowlisted",
        "requested_tool": raw,
        "allowed_tools": allowed,
        "error": (
            f"Executable {raw!r} is not in the Cadence Allegro native batch CLI"
            f" allowlist ({', '.join(allowed)}). Arbitrary commands, paths, and"
            " shell syntax are rejected."
        ),
        "remediation": _BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION,
    }
  key = raw.lower()
  if key.endswith(".exe"):
    key = key[:-4]
  if key not in ALLEGRO_BATCH_CLI_ALLOWLIST:
    return {
        "ok": False,
        "error_code": "batch_cli_not_allowlisted",
        "requested_tool": raw,
        "allowed_tools": allowed,
        "error": (
            f"Executable {raw!r} is not in the Cadence Allegro native batch CLI"
            f" allowlist ({', '.join(allowed)}). Arbitrary shell commands are"
            " rejected."
        ),
        "remediation": _BATCH_CLI_NOT_ALLOWLISTED_REMEDIATION,
    }
  return {
      "ok": True,
      "tool": key,
      "exe_candidates": ALLEGRO_BATCH_CLI_ALLOWLIST[key],
  }


_INTERACTIVE_HELP_ARGS = frozenset({"-h", "-help", "--help", "/?"})
_SPECCTRA_HEADLESS_FLAGS = frozenset({"-nog", "-nographic"})
_SPECCTRA_VERSION_FLAGS = frozenset({"-v", "-version", "--version"})


def validate_batch_cli_non_interactive_args(
    tool_key: str, args_list: Sequence[str]
) -> dict[str, Any] | None:
  """Rejects batch CLI arguments guaranteed to hang headless execution."""
  if tool_key in ("specctra", "router") and (
      not args_list
      or any(
          str(a).strip().lower() in _INTERACTIVE_HELP_ARGS for a in args_list
      )
  ):
    return {
        "status": "error",
        "ok": False,
        "error_code": "batch_cli_interactive_flag",
        "tool": tool_key,
        "error": (
            f"Refused headless {tool_key!r} launch with interactive/empty args"
            f" ({list(args_list)!r}): specctra.exe opens a GUI/interactive"
            " prompt and hangs headless execution until timeout."
        ),
        "remediation": (
            "Invoke Allegro routing commands via `allegro_execute_skill` SKILL"
            " or `allegro_place_and_route_primitives`, or pass `'-nog'` plus a"
            " `.do` script/batch file argument (e.g. `['-nog', '-do',"
            " '<script.do>', '<board.dsn>']`) instead of help flags."
        ),
    }
  if tool_key in ("specctra", "router"):
    norm_tokens = {str(a).strip().lower() for a in args_list}
    if not (norm_tokens & _SPECCTRA_HEADLESS_FLAGS) and not (
        norm_tokens & _SPECCTRA_VERSION_FLAGS
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "batch_cli_requires_nog",
          "tool": tool_key,
          "error": (
              f"Refused headless {tool_key!r} launch without '-nog'"
              f" ({list(args_list)!r}): specctra.exe opens an interactive GUI"
              " window and stalls headless execution unless '-nog' is passed."
          ),
          "remediation": (
              "Pass `'-nog'` in `batch_cli_args` for headless SPECCTRA"
              " execution (e.g. `['-nog', '<board.dsn>', '-do',"
              " '<script.do>']`)."
          ),
      }
  if tool_key == "spif_batch":
    norm_tokens = {str(a).strip().lower() for a in args_list}
    if not args_list or (
        "-i" not in norm_tokens
        and "-h" not in norm_tokens
        and "-?" not in norm_tokens
    ):
      return {
          "status": "error",
          "ok": False,
          "error_code": "batch_cli_requires_input_flag",
          "tool": tool_key,
          "error": (
              "Refused headless 'spif_batch' launch without '-i'"
              f" ({list(args_list)!r}): spif_batch.exe prompts 'Layout"
              " (*.brd):' interactively and stalls until timeout when '-i' is"
              " omitted."
          ),
          "remediation": (
              "Pass `'-i'` before the input board path in `batch_cli_args`"
              " (e.g. `['-i', '{board}', '-o', '<out.dsn>']`); valid"
              " `spif_batch` switches are `[iorch]` (never `'-e'`)."
          ),
      }
  return None


def _parse_batch_cli_args(
    raw_args: Sequence[str] | str | None,
) -> tuple[list[str] | None, str]:
  """Parses `batch_cli_args` into a strict `list[str]` without shell splitting."""
  if raw_args is None:
    return [], ""
  if isinstance(raw_args, str):
    stripped = raw_args.strip()
    if not stripped:
      return [], ""
    try:
      parsed = json.loads(stripped)
    except ValueError as exc:
      return (
          None,
          (
              "batch_cli_args must be a JSON array of strings (no shell"
              f" strings): {exc}"
          ),
      )
    if not isinstance(parsed, list):
      return (
          None,
          "batch_cli_args JSON must decode to a list of string arguments.",
      )
    raw_seq = parsed
  elif isinstance(raw_args, Sequence) and not isinstance(
      raw_args, (bytes, bytearray)
  ):
    raw_seq = list(raw_args)
  else:
    return (
        None,
        "batch_cli_args must be a list of strings or a JSON array string.",
    )

  out: list[str] = []
  for item in raw_seq:
    if isinstance(item, (dict, list, tuple)):
      return (
          None,
          (
              "Each entry in batch_cli_args must be a scalar string/number"
              " argument."
          ),
      )
    s_val = str(item)
    if "\x00" in s_val:
      return None, "Null bytes are not permitted in batch_cli_args."
    out.append(s_val)
  return out, ""


def _normalize_optional_timeout(
    raw: Any, minimum_s: float = 5.0
) -> float | None:
  """Parses optional positive timeout_s, returning None when omitted/invalid."""
  return daemon_http_core.normalize_optional_timeout(raw, minimum_s=minimum_s)


def _resolve_bounded_timeout(
    raw: Any,
    default_s: float = DEFAULT_BATCH_SKILL_TIMEOUT_S,
    minimum_s: float = 5.0,
) -> float:
  """Returns an explicit positive timeout or a bounded default (never None)."""
  parsed = _normalize_optional_timeout(raw, minimum_s=minimum_s)
  if parsed is not None:
    return parsed
  env_default = _normalize_optional_timeout(
      os.environ.get("GEMCAD_ALLEGRO_DEFAULT_TIMEOUT_S", ""),
      minimum_s=minimum_s,
  )
  if env_default is not None:
    return env_default
  return max(minimum_s, float(default_s))


@dataclasses.dataclass
class _FallbackCustomizationSpec:
  provider_name: str = ""
  tools: Sequence[Callable[..., Any]] = ()
  strict_argument_validation: bool = False
  function_call_timeout_seconds: int = dataclasses.field(
      default_factory=lambda: _resolve_function_call_timeout_seconds(3600)
  )


_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

DEFAULT_WORKER_PORTS: tuple[int, ...] = (18786, 18787, 18788, 18789)
DEFAULT_REMOTE_BASE_PORT = 8786
DEFAULT_XBOX_PORTS: tuple[int, ...] = (28786, 28787, 28788, 28789)
LOCK_DIR = (
    "/tmp/allegro_worker_pool_locks"
    if os.name != "nt"
    else os.path.join(tempfile.gettempdir(), "allegro_worker_pool_locks")
)

CLH_CADENCE_LIC_SERVERS = (
    "5280@license-server.local,"
    "5280@license-server.local.example.invalid,"
    "5280@license-server.local.example.invalid"
)
DSPA_CADENCE_LIC_SERVER = "5280@127.0.0.1;5280@127.0.0.1"
UNIFIED_CDS_LIC_FILE = f"{CLH_CADENCE_LIC_SERVERS};{DSPA_CADENCE_LIC_SERVER}"

ALLEGRO_DAEMON_VERSION = "v1_gemcad_allegro_spb241"
_GENERIC_GUEST_USERS = frozenset(
    {"", "user", "root", "nobody", "administrator", "system"}
)


def resolve_caller_ldap(explicit_user: str | None = None) -> str:
  """Resolves the corporate LDAP username of whoever is running the job."""
  return daemon_http_core.resolve_caller_ldap(
      explicit_user,
      env_keys=(
          "GEMCAD_CLIENT_USER",
          "BORG_USER",
          "SUDO_USER",
          "LOGNAME",
          "USER",
          "USERNAME",
      ),
      generic_users=_GENERIC_GUEST_USERS,
      strip_corpagent_prefix=False,
      max_len=64,
      pwd_mod=pwd,
  )


def _try_flock_nb(fd_obj: Any) -> bool:
  """Acquires a non-blocking exclusive file lock on POSIX or Windows."""
  return daemon_http_core.try_flock_nb(fd_obj)


def _funlock(fd_obj: Any) -> None:
  """Releases an advisory file lock on POSIX or Windows."""
  daemon_http_core.funlock(fd_obj)


# Compact bundled reference of core Cadence Allegro SPB 24.1 axl* SKILL APIs
# for instant offline lookup (`lookup_skill_api`) alongside live fboundp checks.
ALLEGRO_SKILL_API_CATALOG: tuple[dict[str, str], ...] = (
    {
        "name": "axlDBGetDesign",
        "category": "cadence_skill_api",
        "signature": "axlDBGetDesign() => d_design",
        "summary": (
            "Returns root database object for the active .brd/.mcm/.sip."
        ),
    },
    {
        "name": "axlOpenDesignForBatch",
        "category": "cadence_skill_api",
        "signature": "axlOpenDesignForBatch(s_designPath s_mode) => t/nil",
        "summary": (
            "Opens a .brd/.mcm/.sip database in 'wf' mode in batch SKILL ('r'"
            " is illegal)."
        ),
    },
    {
        "name": "axlSaveDesign",
        "category": "cadence_skill_api",
        "signature": "axlSaveDesign(?design s_path ?noConfirm t) => t/nil",
        "summary": "Saves the active Cadence Allegro board database to disk.",
    },
    {
        "name": "axlDesignType",
        "category": "cadence_skill_api",
        "signature": "axlDesignType(nil) => s_type",
        "summary": (
            "Queries active database type (board, package, module, symbol)."
        ),
    },
    {
        "name": "axlDBControl",
        "category": "cadence_skill_api",
        "signature": "axlDBControl(s_flag [g_value]) => g_result",
        "summary": (
            "Controls design units, dynamic shape fill mode, and DRC flags."
        ),
    },
    {
        "name": "axlDBTransactionStart",
        "category": "cadence_skill_api",
        "signature": "axlDBTransactionStart() => x_mark",
        "summary": "Starts a rollback-safe database transaction mark.",
    },
    {
        "name": "axlDBTransactionCommit",
        "category": "cadence_skill_api",
        "signature": "axlDBTransactionCommit(x_mark) => t/nil",
        "summary": "Commits all database mutations since x_mark.",
    },
    {
        "name": "axlDBTransactionRollback",
        "category": "cadence_skill_api",
        "signature": "axlDBTransactionRollback(x_mark) => t/nil",
        "summary": "Rolls back all database mutations since x_mark cleanly.",
    },
    {
        "name": "axlDRCUpdate",
        "category": "cadence_skill_api",
        "signature": "axlDRCUpdate([t]) => t/nil",
        "summary": "Recomputes all design rule checks across the active board.",
    },
    {
        "name": "axlDBCreatePath",
        "category": "cadence_skill_api",
        "signature": (
            "axlDBCreatePath(r_path [s_layer [s_netName]]) => l_result"
        ),
        "summary": "Creates routed cline/line geometry (lines + tangent arcs).",
    },
    {
        "name": "axlPathStart",
        "category": "cadence_skill_api",
        "signature": "axlPathStart(l_points [f_width]) => r_path",
        "summary": (
            "Initializes an r_path structure for cline or outline creation."
        ),
    },
    {
        "name": "axlPathLine",
        "category": "cadence_skill_api",
        "signature": "axlPathLine(r_path f_width l_endPt) => r_path",
        "summary": "Appends a straight segment to an r_path.",
    },
    {
        "name": "axlPathArcRadius",
        "category": "cadence_skill_api",
        "signature": (
            "axlPathArcRadius(r_path f_width l_endPt b_cw f_radius) => r_path"
        ),
        "summary": "Appends a smooth tangent/constant-radius arc segment.",
    },
    {
        "name": "axlDBCreateShape",
        "category": "cadence_skill_api",
        "signature": (
            "axlDBCreateShape(o_path b_dynamic [s_layer [s_net]]) => l_res"
        ),
        "summary": (
            "Creates static or dynamic copper pour / board outline shapes."
        ),
    },
    {
        "name": "axlDBCreateVia",
        "category": "cadence_skill_api",
        "signature": "axlDBCreateVia(s_padstack l_xy [s_netName]) => l_res",
        "summary": "Places a padstack via at (x, y) assigned to s_netName.",
    },
    {
        "name": "axlDBCreateNet",
        "category": "cadence_skill_api",
        "signature": "axlDBCreateNet(s_netName) => o_net",
        "summary": "Creates or retrieves a logical net in the board database.",
    },
    {
        "name": "axlDBCreateSymbol",
        "category": "cadence_skill_api",
        "signature": (
            "axlDBCreateSymbol(l_refdef l_xy [b_mirror [f_rot]]) => l_res"
        ),
        "summary": "Places a package footprint symbol on TOP or BOTTOM.",
    },
    {
        "name": "axlTransformObject",
        "category": "cadence_skill_api",
        "signature": (
            "axlTransformObject(o_dbid ?move l_dxdy ?angle f_deg ?mirror b_m)"
        ),
        "summary": (
            "Moves, rotates, or mirrors placed components, vias, or shapes."
        ),
    },
    {
        "name": "axlGetXSection",
        "category": "cadence_skill_api",
        "signature": "axlGetXSection() => l_xsection",
        "summary": (
            "Returns full physical layer stackup (CONDUCTOR, DIELECTRIC,"
            " PLANE)."
        ),
    },
    {
        "name": "axlCreateXSection",
        "category": "cadence_skill_api",
        "signature": (
            "axlCreateXSection(s_parentLayer s_type s_material s_name ...)"
        ),
        "summary": "Adds a copper or dielectric layer to the physical stackup.",
    },
    {
        "name": "axlDBGetDesign",
        "category": "cadence_skill_api",
        "signature": "axlDBGetDesign()",
        "summary": (
            "Returns the active design dbid (`d->name`, `d->bBox`, `d->nets`,"
            " `d->components`, `d->drcs`, `d->symbols`). Does NOT expose"
            " `d->shapes`, `d->clines`, or `d->extents`; use"
            ' `axlDBGetShapes("ETCH")` / `d->bBox` / `axlExtentDB()` instead.'
        ),
    },
    {
        "name": "axlDBGetShapes",
        "category": "cadence_skill_api",
        "signature": "axlDBGetShapes(t_layer)",
        "summary": (
            "Returns shape dbids on a class/subclass (e.g."
            ' `axlDBGetShapes("ETCH")`,'
            ' `axlDBGetShapes("BOARD GEOMETRY/DESIGN_OUTLINE")`).'
        ),
    },
    {
        "name": "axlPolyFromDB",
        "category": "cadence_skill_api",
        "signature": "axlPolyFromDB(o_dbid)",
        "summary": (
            "Converts a shape/dbid to polygon(s) with `p->area` and"
            " `p->vertices`. Each vertex element is `((x y) bulge)` — extract"
            " `pt = car(v)` before `car(pt)`/`cadr(pt)` when formatting floats."
        ),
    },
    {
        "name": "step_out",
        "category": "cadence_batch_cli",
        "signature": "step_out <board.brd> -o <board.stp> -p AP214",
        "summary": (
            "Exports 3D ISO-10303 STEP assembly (board + copper + 3D models)."
        ),
    },
    {
        "name": "extracta",
        "category": "cadence_batch_cli",
        "signature": "extracta -q -s -k <board.brd> <view.txt> <out.txt>",
        "summary": (
            "Extracts structured ASCII tables from binary .brd databases."
        ),
    },
)


_strip_skill_comments_and_strings = daemon_http_core.strip_skill_comments
skill_requires_active_board = daemon_http_core.skill_requires_active_board
check_skill_dry_run_safety = daemon_http_core.check_skill_dry_run_safety
check_skill_non_interactive_safety = (
    daemon_http_core.check_skill_non_interactive_safety
)


_SKILL_PYTHON_WRONG_LANG_RE = re.compile(
    r"^\s*(?:import\s+[A-Za-z_][\w.]*|from\s+[A-Za-z_][\w.]*\s+import\s+"
    r"|def\s+[A-Za-z_]\w*\s*\([^)]*\)\s*:)",
)
_SKILL_PLURAL_SLOT_RE = re.compile(
    r"->\s*(matchgroups|diffpairs)\b", re.IGNORECASE
)
_SKILL_PLURAL_SLOT_HINTS: tuple[tuple[str, str], ...] = (
    (
        "matchgroups",
        (
            "Allegro SKILL `dbid` objects expose singular `->matchgroup`, not"
            " plural `->matchgroups` (which silently returns `nil`)."
        ),
    ),
    (
        "diffpairs",
        (
            "Allegro SKILL `dbid` objects expose singular `->diffpair`, not"
            " plural `->diffpairs` (which silently returns `nil`)."
        ),
    ),
)
_ALLEGRO_CM_MUTATION_RE = re.compile(
    r"\b(?:axlCMDBInit|cmxl[A-Za-z0-9_]*|ravCm[A-Za-z0-9_]*|DrcCm[A-Za-z0-9_]*)\b"
)
_ALLEGRO_CM_MUTATION_WARNING = (
    "Constraint Manager SKILL calls (`axlCMDBInit` / `cmxl*` / `ravCm*`)"
    " executed under headless `-nograph` save a stripped `DBAttachFile` that"
    " can drop `uiCustomization/consmgr.xml` (custom RAVEL checks),"
    " `qbr/QueryRecords.xml`, and `wire_profile_definitions.xml`. Inspect the"
    " saved `.brd` in interactive Allegro or back up custom RAVEL worksheets"
    " before committing."
)


def check_skill_parentheses_and_syntax(code: str) -> dict[str, Any]:
  """Performs fast static parenthesis, quote, and syntax validation on SKILL.

  Catches NUL bytes, unbalanced parentheses, unterminated string literals or
  block comments, and top-level Python code accidentally passed as SKILL.

  Args:
    code: Raw Cadence SKILL source string.

  Returns:
    Dictionary with `ok`, `unclosed_parens`, `unmatched_close_line`,
    `unterminated_string`, and `lint_errors`.
  """
  if "\x00" in code:
    err_msg = "SKILL script contains a NUL byte (`\\x00`)."
    return {
        "ok": False,
        "error": err_msg,
        "unclosed_parens": 0,
        "unmatched_close_line": 0,
        "unterminated_string": False,
        "lint_errors": [{
            "rule": "nul_byte",
            "line": 1,
            "message": err_msg,
        }],
    }
  depth = 0
  open_paren_lines: list[int] = []
  str_start_line = 1
  block_comment_start_line = 1
  in_str = False
  escape = False
  in_comment = False
  in_block_comment = False
  line_no = 1
  line_start_idx = 0
  top_level_code_lines: list[tuple[int, int, int]] = []
  line_started_plain = True
  n = len(code)
  i = 0
  while i < n:
    ch = code[i]
    nxt = code[i + 1] if i + 1 < n else ""
    if ch == "\n":
      if line_started_plain and depth == 0:
        top_level_code_lines.append((line_no, line_start_idx, i))
      line_no += 1
      line_start_idx = i + 1
      in_comment = False
      escape = False
      line_started_plain = not in_str and not in_block_comment
      i += 1
      continue
    if in_comment:
      i += 1
      continue
    if in_block_comment:
      if ch == "*" and nxt == "/":
        in_block_comment = False
        i += 2
      else:
        i += 1
      continue
    if in_str:
      if escape:
        escape = False
      elif ch == "\\":
        escape = True
      elif ch == '"':
        in_str = False
      i += 1
      continue
    if ch == ";":
      in_comment = True
      i += 1
      continue
    if ch == "/" and nxt == "*":
      in_block_comment = True
      block_comment_start_line = line_no
      i += 2
      continue
    if ch == '"':
      in_str = True
      str_start_line = line_no
      i += 1
      continue
    if ch == "(":
      depth += 1
      open_paren_lines.append(line_no)
    elif ch == ")":
      depth -= 1
      if open_paren_lines:
        open_paren_lines.pop()
      if depth < 0:
        err_msg = f"Unmatched closing ')' at line {line_no}."
        return {
            "ok": False,
            "error": err_msg,
            "unclosed_parens": depth,
            "unmatched_close_line": line_no,
            "unterminated_string": False,
            "lint_errors": [{
                "rule": "unmatched_close_paren",
                "line": line_no,
                "message": err_msg,
            }],
        }
    i += 1
  if line_started_plain and depth == 0 and line_start_idx < n:
    top_level_code_lines.append((line_no, line_start_idx, n))
  if in_str:
    err_msg = "Unterminated double-quoted string literal in SKILL code."
    return {
        "ok": False,
        "error": err_msg,
        "unclosed_parens": depth,
        "unmatched_close_line": 0,
        "unterminated_string": True,
        "lint_errors": [{
            "rule": "unterminated_string",
            "line": str_start_line,
            "message": err_msg,
        }],
    }
  if in_block_comment:
    err_msg = (
        "Unterminated `/*` block comment started at line"
        f" {block_comment_start_line} in SKILL code."
    )
    return {
        "ok": False,
        "error": err_msg,
        "unclosed_parens": depth,
        "unmatched_close_line": 0,
        "unterminated_string": False,
        "lint_errors": [{
            "rule": "unterminated_block_comment",
            "line": block_comment_start_line,
            "message": err_msg,
        }],
    }
  if depth != 0:
    err_msg = f"Unbalanced parentheses: {depth} unclosed '(' remaining."
    open_line = open_paren_lines[-1] if open_paren_lines else 1
    return {
        "ok": False,
        "error": err_msg,
        "unclosed_parens": depth,
        "unmatched_close_line": 0,
        "unterminated_string": False,
        "lint_errors": [{
            "rule": "unclosed_paren",
            "line": open_line,
            "message": err_msg,
        }],
    }
  for src_lineno, s_idx, e_idx in top_level_code_lines:
    src_line = code[s_idx:e_idx]
    if _SKILL_PYTHON_WRONG_LANG_RE.match(src_line):
      err_msg = (
          f"Line {src_lineno} looks like Python"
          f" (`{src_line.strip()[:60]}`), whereas `allegro_execute_skill`"
          " expects Cadence SKILL (`axl*` / `procedure(...)`)."
      )
      return {
          "ok": False,
          "error": err_msg,
          "unclosed_parens": 0,
          "unmatched_close_line": 0,
          "unterminated_string": False,
          "lint_errors": [{
              "rule": "python_in_skill",
              "line": src_lineno,
              "message": err_msg,
          }],
      }

  warnings: list[dict[str, Any]] = []
  seen_warn: set[tuple[str, int]] = set()
  hint_map = dict(_SKILL_PLURAL_SLOT_HINTS)
  for w_lineno, w_line in enumerate(
      _strip_skill_comments_and_strings(code).splitlines(), start=1
  ):
    for match in _SKILL_PLURAL_SLOT_RE.finditer(w_line):
      slot_val = match.group(1)
      slot_low = slot_val.lower()
      if (slot_low, w_lineno) not in seen_warn:
        seen_warn.add((slot_low, w_lineno))
        warnings.append({
            "rule": "skill_plural_slot_returns_nil",
            "slot": slot_val,
            "line": w_lineno,
            "message": (
                f"Line {w_lineno}: `->{slot_val}` used. {hint_map[slot_low]}"
            ),
        })
  out_ok: dict[str, Any] = {
      "ok": True,
      "lint_errors": [],
      "unclosed_parens": 0,
      "unmatched_close_line": 0,
      "unterminated_string": False,
  }
  if warnings:
    out_ok["warnings"] = warnings
  return out_ok


def validate_skill_script(code: str) -> dict[str, Any]:
  """Validates SKILL code parentheses and syntax balance."""
  res = check_skill_parentheses_and_syntax(code)
  res["valid"] = res.get("ok", False)
  return res


_BATCH_CLI_SHELL_META_TOKENS = frozenset({
    ">",
    ">>",
    "<",
    "|",
    "&&",
    "||",
    ";",
})


def _preflight_batch_cli_args(
    batch_cli_tool: str,
    batch_cli_args: Any,
) -> dict[str, Any] | None:
  """Runs <1 ms zero-FP argument preflight for allowlisted batch CLI tools."""
  tool_chk = validate_batch_cli_tool(batch_cli_tool)
  if not tool_chk.get("ok"):
    # Reject unallowlisted batch CLIs in <1 ms before SSH/worker dispatch
    # while preserving the exact `batch_cli_not_allowlisted` security contract.
    return {
        "status": "error",
        **tool_chk,
    }
  tool_key = str(tool_chk.get("tool") or "").strip().lower()
  parsed_args: list[str] = []
  issues: list[dict[str, Any]] = []
  if not batch_cli_args:
    parsed_args = []
  elif isinstance(batch_cli_args, str):
    raw_txt = batch_cli_args.strip()
    if "\x00" in raw_txt:
      issues.append({
          "line": 1,
          "code": "batch_cli_nul_byte",
          "message": "`batch_cli_args` contains a NUL byte (`\\x00`).",
          "fix": "Remove NUL/binary bytes from `batch_cli_args`.",
      })
    elif raw_txt.startswith("["):
      try:
        dec = json.loads(raw_txt)
        if not isinstance(dec, list):
          issues.append({
              "line": 1,
              "code": "batch_cli_args_invalid_json",
              "message": "`batch_cli_args` JSON string must decode to a list.",
              "fix": "Pass a JSON array of CLI argument strings.",
          })
        else:
          parsed_args = [str(x) for x in dec]
      except ValueError as exc:
        issues.append({
            "line": 1,
            "code": "batch_cli_args_invalid_json",
            "message": f"Malformed JSON in `batch_cli_args`: {exc}",
            "fix": "Pass a valid JSON array or Python list of CLI arguments.",
        })
    else:
      parsed_args = [raw_txt]
  elif isinstance(batch_cli_args, (list, tuple)):
    parsed_args = [str(x) for x in batch_cli_args]
  else:
    issues.append({
        "line": 1,
        "code": "batch_cli_args_invalid_type",
        "message": (
            "`batch_cli_args` must be a list of strings or a JSON array."
        ),
        "fix": "Pass a list of string arguments for `batch_cli_args`.",
    })

  for idx, tok in enumerate(parsed_args, start=1):
    if "\x00" in tok:
      issues.append({
          "line": idx,
          "code": "batch_cli_nul_byte",
          "message": f"`batch_cli_args[{idx - 1}]` contains a NUL byte.",
          "fix": "Remove NUL bytes from CLI arguments.",
      })
      continue
    s_tok = tok.strip()
    if s_tok in _BATCH_CLI_SHELL_META_TOKENS:
      issues.append({
          "line": idx,
          "code": "batch_cli_shell_operator",
          "message": (
              f"Bare shell operator {s_tok!r} in `batch_cli_args` is passed"
              " literally to argv (no shell) and fails Cadence batch CLIs."
          ),
          "fix": (
              "Remove shell redirection/pipes from `batch_cli_args`; use"
              " `read_output_files_json` or `log_file_path` to capture output."
          ),
      })

  if not issues:
    return validate_batch_cli_non_interactive_args(tool_key, parsed_args)
  first = issues[0]
  return {
      "status": "preflight_check_failed",
      "ok": False,
      "preflight_lint_failed": True,
      "tool": "allegro_execute_skill",
      "batch_cli_tool": tool_key,
      "error_code": str(first["code"]),
      "issues": issues,
      "error": (
          f"Cadence Allegro `{tool_key}` preflight check caught"
          f" {len(issues)} issue(s) before Windows dispatch: {first['message']}"
      ),
      "remediation": str(first["fix"]),
  }


_SKILL_LOAD_CALL_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_?])(?:load[iqs]?|evalfile)\s*\("
    r"|\(\s*(?:load[iqs]?|evalfile)(?=\s))",
    re.IGNORECASE,
)
_SKILL_DOUBLE_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
_SKILL_IDENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\b")


def _strip_skill_comments(code: str) -> str:
  """Strips SKILL line and block comments while preserving string literals."""
  return daemon_http_core.strip_skill_comments(code, strip_strings=False)


def _extract_skill_load_args(comment_stripped: str) -> list[str]:
  """Extracts argument substrings of top-level/nested `load*`/`evalfile` calls."""
  args_out: list[str] = []
  n = len(comment_stripped)
  scan_pos = 0
  in_str = False
  esc = False
  for match in _SKILL_LOAD_CALL_RE.finditer(comment_stripped):
    # Skip matches that occur inside a string literal in one linear pass.
    m_start = match.start()
    while scan_pos < m_start:
      ch = comment_stripped[scan_pos]
      if in_str:
        if esc:
          esc = False
        elif ch == "\\":
          esc = True
        elif ch == '"':
          in_str = False
      elif ch == '"':
        in_str = True
      scan_pos += 1
    if in_str:
      continue
    idx = match.end()
    depth = 1
    arg_start = idx
    in_arg_str = False
    arg_esc = False
    while idx < n and depth > 0:
      ch = comment_stripped[idx]
      if in_arg_str:
        if arg_esc:
          arg_esc = False
        elif ch == "\\":
          arg_esc = True
        elif ch == '"':
          in_arg_str = False
      else:
        if ch == '"':
          in_arg_str = True
        elif ch == "(":
          depth += 1
        elif ch == ")":
          depth -= 1
          if depth == 0:
            break
      idx += 1
    args_out.append(comment_stripped[arg_start:idx].strip())
  return args_out


def _skill_code_loads_aux_file(skill_code: str, aux_path: str) -> bool:
  """Returns True only when `skill_code` actually loads `aux_path`."""
  if not (skill_code or "").strip():
    return False
  aux_norm = aux_path.strip().replace("\\", "/").lower()
  aux_base = os.path.basename(aux_norm)
  if not aux_base:
    return False
  if aux_base.endswith(".ils"):
    aux_stem = aux_base[:-4]
  elif aux_base.endswith(".il"):
    aux_stem = aux_base[:-3]
  else:
    aux_stem = ""

  def _matches_target(raw_lit: str) -> bool:
    target = raw_lit.strip().replace("\\", "/").lower()
    if not target:
      return False
    target_base = os.path.basename(target)
    if (
        target == aux_norm
        or target_base == aux_base
        or target.endswith("/" + aux_base)
    ):
      return True
    if aux_stem and (
        target == aux_stem
        or target_base == aux_stem
        or target.endswith("/" + aux_stem)
    ):
      return True
    return False

  comment_stripped = _strip_skill_comments(skill_code)
  load_args = _extract_skill_load_args(comment_stripped)
  if not load_args:
    return False

  for arg_text in load_args:
    if not arg_text:
      continue
    if arg_text.startswith('"'):
      lit_m = _SKILL_DOUBLE_QUOTED_RE.match(arg_text)
      if lit_m and _matches_target(lit_m.group(1)):
        return True
      continue
    # Non-literal expression inside load(...), e.g. strcat(dir "/foo.il").
    for lit_m in _SKILL_DOUBLE_QUOTED_RE.finditer(arg_text):
      lit_low = lit_m.group(1).replace("\\", "/").lower()
      if _matches_target(lit_low) or aux_base in lit_low:
        return True
    ident_m = _SKILL_IDENT_RE.match(arg_text)
    if ident_m:
      var_name = ident_m.group(1)
      name_pats = [re.escape(aux_base)]
      if aux_stem:
        name_pats.append(rf'(?:["/\\]|^){re.escape(aux_stem)}(?:["/\\]|$)')
      target_alt = "|".join(name_pats)
      bind_pat = re.compile(
          rf"(?:(?<![A-Za-z0-9_?]){re.escape(var_name)}\s*="
          rf"|\b(?:setq|set|foreach|let)\b[^\n;]*\b{re.escape(var_name)}\b)"
          rf"[^\n]*(?:{target_alt})",
          re.IGNORECASE,
      )
      if bind_pat.search(comment_stripped):
        return True
  return False


def preflight_allegro_skill_call(
    *,
    skill_code: str = "",
    batch_cli_tool: str = "",
    batch_cli_args: Any = None,
    auxiliary_files_json: Any = "",
    read_output_files_json: Any = "",
    extra_library_paths_json: Any = "",
    job_id: str = "",
    cancel_job_id: str = "",
) -> dict[str, Any] | None:
  """Runs <1 ms local static validation before any SSH/worker/disk side effects."""
  if (job_id or "").strip() or (cancel_job_id or "").strip():
    return None
  aux_skill_files: list[tuple[str, str]] = []
  aux_raw = (
      json.dumps(auxiliary_files_json)
      if isinstance(auxiliary_files_json, (Mapping, list))
      else str(auxiliary_files_json or "")
  )
  if aux_raw.strip():
    try:
      parsed_aux = json.loads(aux_raw)
    except ValueError as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_auxiliary_files_json",
          "error": f"Invalid auxiliary_files_json: {exc}",
      }
    if isinstance(parsed_aux, Mapping):
      for aux_path, aux_content in parsed_aux.items():
        if str(aux_path).lower().endswith((".il", ".ils")) and isinstance(
            aux_content, str
        ):
          aux_skill_files.append((str(aux_path), aux_content))
    elif isinstance(parsed_aux, list):
      for entry in parsed_aux:
        if isinstance(entry, Mapping):
          aux_path = str(entry.get("path") or "")
          aux_content = entry.get("content")
          if aux_path.lower().endswith((".il", ".ils")) and isinstance(
              aux_content, str
          ):
            aux_skill_files.append((aux_path, aux_content))
    else:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_auxiliary_files_json",
          "error": (
              "auxiliary_files_json must be a JSON object mapping"
              " {path: content} or a list of {path, content} objects."
          ),
      }

  reads_raw = (
      json.dumps(read_output_files_json)
      if isinstance(read_output_files_json, (Mapping, list))
      else str(read_output_files_json or "")
  )
  if reads_raw.strip():
    try:
      parsed_reads = json.loads(reads_raw)
    except ValueError as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_read_output_files_json",
          "error": f"Invalid read_output_files_json: {exc}",
      }
    if not isinstance(parsed_reads, list):
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_read_output_files_json",
          "error": (
              "read_output_files_json must be a JSON list of file paths or"
              ' {"path": ..., "as_base64": ..., "save_local_path": ...}'
              " objects."
          ),
      }
    for entry in parsed_reads:
      if isinstance(entry, str):
        continue
      if isinstance(entry, Mapping):
        if not str(entry.get("path") or "").strip():
          return {
              "status": "error",
              "ok": False,
              "error_code": "invalid_read_output_files_json",
              "error": (
                  "Each dict entry in read_output_files_json must include a"
                  " non-empty 'path'."
              ),
          }
      else:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_read_output_files_json",
            "error": (
                "read_output_files_json entries must be strings or"
                ' {"path": ...} dicts.'
            ),
        }

  if (batch_cli_tool or "").strip():
    return _preflight_batch_cli_args(batch_cli_tool, batch_cli_args)

  has_skill = bool((skill_code or "").strip())
  if not has_skill and not aux_skill_files:
    return None

  if has_skill:
    lint = check_skill_parentheses_and_syntax(skill_code)
    if not lint["ok"]:
      return {
          "status": "lint_failed",
          "ok": False,
          "error": (
              str(lint.get("error") or "").strip()
              or "SKILL static syntax/parenthesis validation failed."
          ),
          "lint": lint,
      }
    safety = check_skill_non_interactive_safety(skill_code)
    if not safety["ok"]:
      return {
          "status": "error",
          "ok": False,
          "preflight_lint_failed": True,
          "error_code": "blocked_interactive_skill",
          "blocking_calls": safety["blocking_calls"],
          "lint": lint,
          "error": safety["error"],
      }

  for aux_path, aux_content in aux_skill_files:
    if not aux_content.strip():
      continue
    aux_lint = check_skill_parentheses_and_syntax(aux_content)
    if not aux_lint["ok"]:
      aux_err = (
          str(aux_lint.get("error") or "").strip()
          or "SKILL static syntax/parenthesis validation failed."
      )
      return {
          "status": "lint_failed",
          "ok": False,
          "auxiliary_file": aux_path,
          "error": f"[{aux_path}] {aux_err}",
          "lint": aux_lint,
      }
    loads_aux = bool(
        has_skill and _skill_code_loads_aux_file(skill_code, aux_path)
    )
    if loads_aux:
      aux_safety = check_skill_non_interactive_safety(aux_content)
      if not aux_safety["ok"]:
        return {
            "status": "error",
            "ok": False,
            "preflight_lint_failed": True,
            "error_code": "blocked_interactive_skill",
            "auxiliary_file": aux_path,
            "blocking_calls": aux_safety["blocking_calls"],
            "lint": aux_lint,
            "error": f"[{aux_path}] {aux_safety['error']}",
        }
  extra_raw = (
      json.dumps(extra_library_paths_json)
      if isinstance(extra_library_paths_json, (Mapping, list))
      else str(extra_library_paths_json or "")
  )
  if extra_raw.strip():
    try:
      parsed_extra = json.loads(extra_raw)
    except ValueError as exc:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_extra_library_paths_json",
          "error": f"Invalid extra_library_paths_json: {exc}",
      }
    if not isinstance(parsed_extra, list):
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_extra_library_paths_json",
          "error": (
              "extra_library_paths_json must be a JSON list of directory paths."
          ),
      }
  return None


def lookup_allegro_skill_catalog(
    query: str, category: str = ""
) -> list[dict[str, str]]:
  """Searches the bundled Cadence Allegro SPB 24.1 SKILL/CLI catalog."""
  q = query.strip().lower()
  cat = category.strip().lower()
  matches: list[dict[str, str]] = []
  for item in ALLEGRO_SKILL_API_CATALOG:
    if cat and item["category"].lower() != cat:
      continue
    hay = f"{item['name']} {item['signature']} {item['summary']}".lower()
    if not q or q in hay:
      matches.append(dict(item))
  return matches


(
    ALLEGRO_WINDOWS_WORKER_DAEMON_PY,
    ALLEGRO_DAEMON_VERSION,
) = daemon_http_core.load_and_stamp_pool_daemon(
    __file__,
    "allegro_pool_daemon.py",
    "v3_gemcad_allegro_",
    hydrate_runtime_introspect=True,
)


@dataclasses.dataclass
class AllegroStatefulSession:
  """Stateful Cadence Allegro SPB 24.1 worker lease for MCP and XBox evals."""

  worker_ports: Sequence[int] = DEFAULT_WORKER_PORTS
  lock_dir: str = LOCK_DIR
  scratch_dir: str = ""
  preferred_slot: int = -1
  client_user: str = ""

  def __post_init__(self) -> None:
    self._leased_slot: int = -1
    self._leased_port: int = 0
    self._lock_fd: Any = None
    self._active_board: str = ""
    self._uplink_active_cold_boot_retry: bool = False
    self.client_user = resolve_caller_ldap(self.client_user)
    if not self.scratch_dir:
      self.scratch_dir = tempfile.mkdtemp(prefix="gemcad_allegro_")
    os.makedirs(self.scratch_dir, exist_ok=True)
    os.makedirs(self.lock_dir, exist_ok=True)

  @property
  def leased_port(self) -> int:
    return self._leased_port

  @property
  def leased_slot(self) -> int:
    return self._leased_slot

  def close(self) -> None:
    """Releases the exclusive worker slot lock."""
    if self._lock_fd is not None:
      _funlock(self._lock_fd)
      try:
        self._lock_fd.close()
      except OSError:
        pass
      self._lock_fd = None
    self._leased_slot = -1
    self._leased_port = 0

  def _probe_port_health_status(
      self,
      port: int,
      timeout_s: float = DEFAULT_LEASE_HEALTH_TIMEOUT_S,
  ) -> str:
    """Probes `/health` and classifies reachable/disconnected/timeout/refused."""
    status_tag, _ = daemon_http_core.probe_http_health_status(
        _LOOPBACK_OPENER,
        port,
        headers=_allegro_loopback_headers(self.client_user),
        timeout_s=timeout_s,
    )
    return status_tag

  def _probe_port_health(self, port: int) -> bool:
    """Returns True when loopback worker `/health` responds HTTP 200."""
    return self._probe_port_health_status(port) == "ok"

  def _claim_slot_lock(self, idx: int, port: int) -> Any | None:
    """Acquires and returns the exclusive slot lock FD, or None if held."""
    lock_path = os.path.join(self.lock_dir, f"slot_{idx}_{port}.lock")
    fd = open(lock_path, "a+", encoding="utf-8")  # pylint: disable=consider-using-with
    try:
      if not _try_flock_nb(fd):
        fd.close()
        return None
      return fd
    except BaseException:
      _funlock(fd)
      try:
        fd.close()
      except OSError:
        pass
      raise

  def _ensure_lease(self) -> int:
    if self._leased_port > 0:
      return self._leased_port
    health_timeout_s = DEFAULT_LEASE_HEALTH_TIMEOUT_S
    raw_timeout = os.environ.get(
        "GEMCAD_ALLEGRO_LEASE_HEALTH_TIMEOUT_S", ""
    ).strip()
    if raw_timeout:
      try:
        parsed_timeout = float(raw_timeout)
        if parsed_timeout > 0:
          health_timeout_s = parsed_timeout
      except ValueError:
        pass

    indices = list(range(len(self.worker_ports)))
    if 0 <= self.preferred_slot < len(indices):
      indices.remove(self.preferred_slot)
      indices.insert(0, self.preferred_slot)

    # Filter out slots already held by another session before probing.
    candidates: list[tuple[int, int]] = []
    for idx in indices:
      port = int(self.worker_ports[idx])
      probe_fd = self._claim_slot_lock(idx, port)
      if probe_fd is None:
        continue
      _funlock(probe_fd)
      try:
        probe_fd.close()
      except OSError:
        pass
      candidates.append((idx, port))

    timed_out_candidates: list[tuple[int, int]] = []
    saw_uplink_disconnected = False

    def _run_probe_pass(
        probe_list: Sequence[tuple[int, int]], timeout_s: float
    ) -> int | None:
      nonlocal timed_out_candidates, saw_uplink_disconnected
      timed_out_candidates = []
      if len(probe_list) == 1:
        idx, port = probe_list[0]
        # Respect existing `_probe_port_health` mocks during default probe.
        if timeout_s == DEFAULT_LEASE_HEALTH_TIMEOUT_S and (
            type(self)._probe_port_health
            is not AllegroStatefulSession._probe_port_health
            or "_probe_port_health" in self.__dict__
        ):
          status_tag = "ok" if self._probe_port_health(port) else "refused"
        else:
          status_tag = self._probe_port_health_status(port, timeout_s=timeout_s)
        if status_tag == "ok":
          lock_fd = self._claim_slot_lock(idx, port)
          if lock_fd is not None:
            self._leased_slot = idx
            self._leased_port = port
            self._lock_fd = lock_fd
            return port
        elif status_tag == "uplink_client_disconnected":
          saw_uplink_disconnected = True
        elif status_tag == "timeout":
          timed_out_candidates.append((idx, port))
        return None

      pool = concurrent.futures.ThreadPoolExecutor(
          max_workers=len(probe_list),
          thread_name_prefix="gemcad-allegro-lease",
      )
      use_legacy_mock = timeout_s == DEFAULT_LEASE_HEALTH_TIMEOUT_S and (
          type(self)._probe_port_health
          is not AllegroStatefulSession._probe_port_health
          or "_probe_port_health" in self.__dict__
      )
      try:
        future_to_slot = {}
        for idx, port in probe_list:
          if use_legacy_mock:
            fut = pool.submit(self._probe_port_health, port)
          else:
            fut = pool.submit(
                self._probe_port_health_status, port, timeout_s=timeout_s
            )
          future_to_slot[fut] = (idx, port)
        probe_results: dict[int, str] = {}
        for fut in concurrent.futures.as_completed(future_to_slot):
          done_idx, done_port = future_to_slot[fut]
          try:
            raw_res = fut.result()
            if isinstance(raw_res, bool):
              tag = "ok" if raw_res else "refused"
            else:
              tag = str(raw_res)
          except Exception:  # pylint: disable=broad-exception-caught
            tag = "refused"
          probe_results[done_idx] = tag
          if tag == "uplink_client_disconnected":
            saw_uplink_disconnected = True
          elif tag == "timeout":
            timed_out_candidates.append((done_idx, done_port))
          # Pick the highest-priority healthy slot once no earlier candidate
          # is still pending.
          for cand_idx, cand_port in probe_list:
            if cand_idx not in probe_results:
              break
            if probe_results[cand_idx] != "ok":
              continue
            lock_fd = self._claim_slot_lock(cand_idx, cand_port)
            if lock_fd is not None:
              self._leased_slot = cand_idx
              self._leased_port = cand_port
              self._lock_fd = lock_fd
              return cand_port
            probe_results[cand_idx] = "locked"
      finally:
        pool.shutdown(wait=False, cancel_futures=True)
      return None

    if candidates:
      leased = _run_probe_pass(candidates, health_timeout_s)
      if leased is not None:
        return leased
      if (
          not raw_timeout
          and bool(getattr(self, "_uplink_active_cold_boot_retry", False))
          and timed_out_candidates
          and not saw_uplink_disconnected
      ):
        leased = _run_probe_pass(timed_out_candidates, 6.5)
        if leased is not None:
          return leased

    if saw_uplink_disconnected:
      if _is_external_mode():
        raise RuntimeError(
            "No reachable Cadence Allegro worker slots on ports "
            f"{list(self.worker_ports)} (uplink_client_disconnected). "
            "Verify your local Windows worker daemon or SSH tunnel and re-run "
            "`gemcad_setup(adapter='allegro')`."
        )
      raise RuntimeError(
          "No reachable Cadence Allegro worker slots on ports "
          f"{list(self.worker_ports)} (GemCAD Windows uplink broker is active "
          "but no Windows `gemcad-connect` client is connected: "
          "uplink_client_disconnected). Run `gemcad-connect` in Windows "
          "PowerShell or Command Prompt."
      )
    if timed_out_candidates:
      if _is_external_mode():
        raise RuntimeError(
            "No reachable Cadence Allegro worker slots on ports "
            f"{list(self.worker_ports)} (worker bridge accepted connections "
            "but `/health` timed out; Windows worker daemon may still be "
            "cold-starting or hung). Retry once or re-run "
            "`gemcad_setup(adapter='allegro')`."
        )
      raise RuntimeError(
          "No reachable Cadence Allegro worker slots on ports "
          f"{list(self.worker_ports)} (worker bridge accepted connections but "
          "`/health` timed out; Windows worker daemon may still be "
          "cold-starting or hung). Retry once or inspect your Windows "
          "`gemcad-connect` console."
      )
    if _is_external_mode():
      raise RuntimeError(
          "No reachable Cadence Allegro worker slots on ports"
          f" {list(self.worker_ports)}. Run `gemcad_setup(adapter='allegro')`."
      )
    raise RuntimeError(
        "No reachable Cadence Allegro worker slots on ports"
        f" {list(self.worker_ports)}. Run `gemcad_setup(adapter='allegro')` or"
        " `gemcad-connect`."
    )

  def _rpc(
      self,
      method: str,
      path: str,
      payload: Mapping[str, Any] | None = None,
      timeout: float | None = None,
  ) -> dict[str, Any]:
    port = self._ensure_lease()
    eff_payload = dict(payload or {})
    req_batch = _normalize_optional_timeout(eff_payload.get("timeout_s"))
    if req_batch is not None:
      eff_timeout: float = req_batch + 60.0
    elif timeout is not None and float(timeout) > 0:
      eff_timeout = float(timeout)
    else:
      eff_timeout = DEFAULT_RPC_TIMEOUT_S
    if method == "POST":
      eff_payload.setdefault("client_user", self.client_user)
    headers = _allegro_loopback_headers(
        self.client_user, **{"X-GemCAD-Timeout-Seconds": str(eff_timeout)}
    )
    probe_path = path.split("?", 1)[0]
    ok, res, health_diag = daemon_http_core.loopback_http_json_request(
        _LOOPBACK_OPENER,
        port,
        path,
        method=method,
        payload=eff_payload if method == "POST" else None,
        headers=headers,
        health_headers=_allegro_loopback_headers(self.client_user),
        timeout_s=eff_timeout,
        health_timeout_s=3.0,
        tag_http_error_fields=True,
        on_uplink_disconnect=self.close,
    )
    if ok:
      if probe_path == "/health" and res.get("http_code") in (503, 504):
        self.close()
      return res
    if not res.get("timed_out"):
      exc = res["exc"]
      if (
          isinstance(exc, urllib.error.HTTPError)
          and probe_path == "/health"
          and exc.code in (503, 504)
      ):
        self.close()
      raise exc
    if probe_path == "/health":
      self.close()
    action_name = (
        str(eff_payload.get("action") or path)
        if isinstance(eff_payload, dict)
        else str(path)
    )
    resident_info = health_diag.get("resident_worker")
    if not isinstance(resident_info, dict):
      resident_info = {}
    is_status_probe = probe_path in ("/health", "/capabilities")
    if is_status_probe:
      if _is_external_mode():
        err_msg = (
            f"Cadence Allegro worker `{action_name}` probe timed out after"
            f" {eff_timeout:.1f}s waiting for the Windows worker or SSH"
            " tunnel to respond (status endpoints are non-blocking, so this"
            " indicates a stalled tunnel or unresponsive Windows daemon"
            " rather than a slow SKILL script)."
        )
        rem_msg = (
            "Verify the local Windows Allegro worker daemon or SSH port"
            " forward is running and responsive, or re-run"
            " `gemcad_setup(adapter='allegro')`."
        )
      else:
        err_msg = (
            f"Cadence Allegro worker `{action_name}` probe timed out after"
            f" {eff_timeout:.1f}s waiting for the Windows worker or"
            " SSH/Uplink bridge to respond (status endpoints are"
            " non-blocking, so this indicates a stalled tunnel/uplink or"
            " unresponsive Windows daemon rather than a slow SKILL script)."
        )
        rem_msg = (
            "Verify the GemCAD Windows uplink/SSH tunnel on Windows (run"
            " `gemcad-connect` or"
            r" `%USERPROFILE%\.local\bin\gemcad-connect.cmd`) or re-run"
            " `gemcad_setup(adapter='allegro')`."
        )
    else:
      err_msg = (
          f"Cadence Allegro RPC ({action_name}) timed out after"
          f" {eff_timeout:.1f}s before the Windows worker returned a"
          " response. A long-running SKILL loop, DRC update, or modal"
          " Allegro dialog may have stalled execution."
      )
      rem_msg = (
          "Inspect open Allegro dialogs or slow SKILL loops (for"
          " `allegro_query_drc_and_dfm`, keep `recompute_drc=False` on"
          " large boards when cached DRCs suffice), split heavy SKILL"
          " passes into smaller batches, or pass a larger explicit"
          " `timeout_s`."
      )
    return {
        "status": "error",
        "ok": False,
        "error_code": "allegro_rpc_timeout",
        "action": action_name,
        "timeout_s": round(float(eff_timeout), 2),
        "active_board": str(
            resident_info.get("board_path")
            or getattr(self, "_active_board", "")
            or ""
        ),
        "resident_alive": bool(resident_info.get("alive", False)),
        "error": err_msg,
        "remediation": rem_msg,
    }

  def _save_viewport_png(
      self, payload: dict[str, Any], tag: str = "board"
  ) -> dict[str, Any]:
    b64 = str(payload.pop("viewport_png_b64", "") or "")
    if b64:
      out_p = os.path.join(
          self.scratch_dir, f"allegro_{tag}_{int(time.time()*1000)}.png"
      )
      pathlib.Path(out_p).write_bytes(base64.b64decode(b64))
      payload["viewport_png"] = out_p
    return payload

  def allegro_session_info(self) -> dict[str, Any]:
    """Inspects active Cadence Allegro worker lease health, open board path, and live IPC status."""
    health = self._rpc("GET", "/health", timeout=10.0)
    health_dict = health if isinstance(health, Mapping) else {}
    health_status = str(health_dict.get("status") or "").strip().lower()
    health_err_code = str(health_dict.get("error_code") or "").strip().lower()
    needs_reconnect = bool(
        health_dict.get("needs_ssh_reconnect")
        or health_status == "needs_ssh_reconnect"
        or health_err_code == "uplink_client_disconnected"
        or (
            health_dict.get("http_code") == 503
            and "uplink_client_disconnected" in str(
                health_dict.get("error") or ""
            ).lower()
        )
    )
    is_unreachable = health_status in (
        "worker_unreachable",
        "unreachable",
    ) or (
        "uplink_connected" in health_dict
        and not bool(health_dict.get("uplink_connected"))
    )
    if needs_reconnect or is_unreachable:
      external_mode = _is_external_mode()
      out_unreach: dict[str, Any] = {
          "status": (
              "needs_ssh_reconnect" if needs_reconnect else "worker_unreachable"
          ),
          "ok": False,
          "leased_slot": self._leased_slot,
          "leased_port": self._leased_port,
          "scratch_dir": self.scratch_dir,
          "worker_health": health,
      }
      if needs_reconnect:
        out_unreach["needs_ssh_reconnect"] = True
        if not external_mode:
          out_unreach["uplink_disconnected"] = True
      copy_keys: tuple[str, ...] = (
          "error_code",
          "error",
          "remediation",
          "http_code",
          "windows_host",
      )
      if not external_mode:
        copy_keys += (
            "windows_reconnect_command",
            "windows_reconnect_fallback_command",
        )
      for key in copy_keys:
        if health_dict.get(key) not in (None, ""):
          out_unreach[key] = health_dict[key]
      return out_unreach
    if health_status == "error" or (
        "ok" in health_dict and not bool(health_dict.get("ok"))
    ):
      out_err: dict[str, Any] = {
          "status": "error",
          "ok": False,
          "leased_slot": self._leased_slot,
          "leased_port": self._leased_port,
          "scratch_dir": self.scratch_dir,
          "worker_health": health,
      }
      for key in ("error_code", "error", "remediation", "http_code"):
        if health_dict.get(key) not in (None, ""):
          out_err[key] = health_dict[key]
      return out_err
    resident = health_dict.get("resident_worker")
    is_busy = bool(
        health_dict.get("busy_executing")
        or (isinstance(resident, Mapping) and resident.get("busy"))
    )
    out: dict[str, Any] = {
        "status": "ok",
        "leased_slot": self._leased_slot,
        "leased_port": self._leased_port,
        "scratch_dir": self.scratch_dir,
        "worker_health": health,
    }
    if is_busy:
      out["busy"] = True
      if isinstance(resident, Mapping) and resident.get("active_job_id"):
        out["active_job_id"] = str(resident["active_job_id"])
    return out

  def allegro_entitlement_audit(
      self,
      probe_flexnet: bool = True,
      skill_api_query: str = "",
      skill_api_category: str = "",
  ) -> dict[str, Any]:
    """Audits Cadence SPB 24.1 binaries, FlexLM seat counts, and searches the SPB 24.1 SKILL catalog.

    Args:
      probe_flexnet: Whether to query live `lmstat` against configured FlexNet
        license server endpoints.
      skill_api_query: Optional function name or keyword (e.g.
        'axlDBCreatePath', 'step_out') to search in the bundled SPB 24.1 API
        catalog.
      skill_api_category: Optional category filter ('cadence_skill_api' or
        'cadence_batch_cli').

    Returns:
      Entitlement audit status, license availability, and matching SKILL
      catalog entries.
    """
    caps: dict[str, Any] = {}
    try:
      caps = (
          self._rpc("GET", "/capabilities", timeout=25.0)
          if probe_flexnet
          else self._rpc("GET", "/health", timeout=12.0)
      )
    except Exception as exc:  # pylint: disable=broad-exception-caught
      caps = {"worker_reachable": False, "note": str(exc)}
    catalog_hits = (
        lookup_allegro_skill_catalog(skill_api_query, skill_api_category)
        if (skill_api_query or skill_api_category)
        else list(ALLEGRO_SKILL_API_CATALOG[:8])
    )
    caps_dict = caps if isinstance(caps, Mapping) else {}
    caps_status = str(caps_dict.get("status") or "").strip().lower()
    caps_failed = (
        caps_status in ("error", "worker_unreachable", "needs_ssh_reconnect")
        or (
            "worker_reachable" in caps_dict
            and not caps_dict["worker_reachable"]
        )
        or (bool(caps_dict.get("error")) and caps_status != "ok")
    )
    out_status = "ok"
    if caps_failed:
      out_status = (
          caps_status
          if caps_status in ("worker_unreachable", "needs_ssh_reconnect")
          else "error"
      )
    out: dict[str, Any] = {
        "status": out_status,
        "capabilities": caps,
        "skill_catalog_matches": catalog_hits,
    }
    if caps_failed:
      out["ok"] = False
      for err_key in (
          "error_code",
          "error",
          "http_code",
          "note",
          "remediation",
      ):
        if caps_dict.get(err_key) not in (None, ""):
          out[err_key] = caps_dict[err_key]
      if "error" not in out:
        out["error"] = str(
            caps_dict.get("note")
            or caps_dict.get("error_code")
            or "Windows Allegro worker bridge audit failed."
        )
    if isinstance(caps, Mapping):
      for key in (
          "licenses_reachable",
          "tcp_reachable",
          "lmutil_found",
          "server_reachability",
          "unreachable_license_servers",
          "remediation",
      ):
        if key in caps and key not in out:
          out[key] = caps[key]
    return out

  def allegro_new_or_open_board(
      self,
      windows_file_path: str = "",
      linux_file_path: str = "",
      board_name: str = "gemcad_pcb.brd",
      mode: str = "working_copy",
      width_mm: float = 60.0,
      height_mm: float = 40.0,
      timeout_s: float | None = None,
      inspect_on_open: bool = False,
      allow_library_write: bool = False,
  ) -> dict[str, Any]:
    """Creates a new `.brd` board with millimeter outline or opens an existing `.brd`/`.mcm`/`.sip` safely.

    Args:
      windows_file_path: Optional `.brd` path on Windows (`C:\\...`).
      linux_file_path: Optional `.brd` path on Linux/macOS to upload to the
        Windows sandbox.
      board_name: Filename when creating a new board or staging
        `linux_file_path`.
      mode: `'working_copy'` (default safe sandbox clone) or `'in_place'`.
      width_mm: Initial board outline X width in millimeters when creating a new
        board.
      height_mm: Initial board outline Y height in millimeters when creating a
        new board.
      timeout_s: Optional execution timeout in seconds (leave unset for no
        artificial tool cutoff on dense server boards).
      inspect_on_open: When False (default), staging an existing board file
        returns immediately after verifying the file instead of spawning a cold
        no-op batch Allegro boot. Set True to run a full batch open check.
      allow_library_write: Must be explicitly set True (after user confirmation)
        when using `mode='in_place'` on a file inside a protected
        central/released Cadence library root.
    """
    b64 = ""
    if linux_file_path:
      expanded_linux = os.path.expanduser(linux_file_path.strip())
      if not os.path.isfile(expanded_linux):
        return {
            "status": "error",
            "error_code": "file_not_found",
            "active_board_path": "",
            "error": f"Linux board file not found: {linux_file_path!r}",
        }
      b64 = base64.b64encode(pathlib.Path(expanded_linux).read_bytes()).decode(
          "ascii"
      )
      board_name = os.path.basename(expanded_linux)
    rpc_body: dict[str, Any] = {
        "action": "open_or_stage_board",
        "windows_file_path": windows_file_path,
        "board_bytes_b64": b64,
        "board_name": board_name,
        "mode": mode,
        "width_mm": width_mm,
        "height_mm": height_mm,
        "inspect_on_open": bool(inspect_on_open),
        "allow_library_write": bool(allow_library_write),
    }
    if timeout_s is not None:
      rpc_body["timeout_s"] = timeout_s
    res = self._rpc("POST", "/rpc", rpc_body)
    if res.get("status") == "ok" and res.get("active_board_path"):
      self._active_board = str(res["active_board_path"])
    return res

  def _resolve_active_board_path(self, explicit_board_path: str = "") -> str:
    """Resolves the active board path, preferring directory-qualified paths."""
    explicit = str(explicit_board_path or "").strip()
    if explicit:
      return explicit
    cands = [
        str(cand or "").strip()
        for cand in (
            getattr(self, "_active_board", ""),
            getattr(self, "_source_board_path", ""),
        )
    ]
    for text in cands:
      if text and ("\\" in text or "/" in text):
        return text
    for text in cands:
      if text:
        return text
    return ""

  def allegro_inspect_board_and_stackup(
      self,
      timeout_s: float | None = None,
      force_refresh: bool = False,
  ) -> dict[str, Any]:
    """Reads structured board extents, units, physical copper/dielectric stackup, and placement/routing counts.

    Uses the zero-license `extracta.exe` fast-path and `(mtime, size)` snapshot
    cache when available (hydrating `gemcad_query_model_db` ECAD tables),
    falling back transparently to SKILL if `extracta.exe` is unavailable.

    Args:
      timeout_s: Optional execution timeout in seconds (defaults to bounded 120s
        watchdog).
      force_refresh: When True, bypasses the cached `(mtime, size)` board
        snapshot and re-runs extraction.
    """
    eff_timeout = _resolve_bounded_timeout(timeout_s, DEFAULT_INSPECT_TIMEOUT_S)
    active_brd = self._resolve_active_board_path()
    rpc_body: dict[str, Any] = {
        "action": "inspect_board",
        "force_refresh": bool(force_refresh),
        "include_drcs": True,
        "timeout_s": eff_timeout,
    }
    if active_brd:
      rpc_body["board_path"] = active_brd
    res = self._rpc("POST", "/rpc", rpc_body)
    if "Unknown Allegro daemon action" in str(res.get("error") or ""):
      expr = """
let((l_xs l_out n_xs d n_clines n_shapes)
  d = axlDBGetDesign()
  l_xs = errset(axlGetXSection() nil)
  l_out = if(l_xs then car(l_xs) else nil)
  n_xs = if(listp(l_out) then length(l_out) else 0)
  n_clines = 0
  foreach(nt (d->nets || nil)
    foreach(br (nt->branches || nil)
      foreach(ch (br->children || nil)
        when(ch->objType == "path" n_clines = n_clines + 1)
      )
    )
  )
  n_shapes = length((car(errset(axlDBGetShapes("ETCH") nil)) || nil))
  sprintf(nil "xsection_layers=%d,nets=%d,clines=%d,shapes=%d,drcs=%d"
    n_xs
    length(d->nets)
    n_clines
    n_shapes
    length(d->drcs)
  )
)
"""
      fb_body: dict[str, Any] = {
          "action": "eval_skill",
          "expression": expr,
          "mutating": False,
          "timeout_s": eff_timeout,
      }
      if active_brd:
        fb_body["board_path"] = active_brd
      res = self._rpc("POST", "/rpc", fb_body)
    return self._save_viewport_png(res, "summary")

  def allegro_query_drc_and_dfm(
      self,
      recompute_drc: bool = True,
      timeout_s: float | None = None,
  ) -> dict[str, Any]:
    """Runs `axlDRCUpdate` (when `recompute_drc=True`) or reads DRC markers via `extracta.exe` fast-path.

    Args:
      recompute_drc: If True, forces a full DRC update before reading
        violations. If False, reads existing DRC markers directly via
        zero-license `extracta.exe` / snapshot cache.
      timeout_s: Optional execution timeout in seconds (defaults to bounded 180s
        watchdog).

    Returns:
      Dictionary containing DRC violation counts, structured `ecad_drcs` /
      `drc_sample` entries, and execution metadata.
    """
    eff_timeout = _resolve_bounded_timeout(
        timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
    )
    active_brd = self._resolve_active_board_path()
    rpc_body: dict[str, Any] = {
        "action": "query_drc",
        "recompute_drc": bool(recompute_drc),
        "timeout_s": eff_timeout,
    }
    if active_brd:
      rpc_body["board_path"] = active_brd
    res = self._rpc("POST", "/rpc", rpc_body)
    if "Unknown Allegro daemon action" in str(res.get("error") or ""):
      fb_body: dict[str, Any] = {
          "action": "eval_skill",
          "expression": "axlDRCUpdate(t)" if recompute_drc else "t",
          "mutating": recompute_drc,
          "timeout_s": eff_timeout,
      }
      if active_brd:
        fb_body["board_path"] = active_brd
      res = self._rpc("POST", "/rpc", fb_body)
    return self._save_viewport_png(res, "drc")

  def write_sandbox_file(
      self,
      path: str,
      content: str = "",
      content_b64: str = "",
      overwrite: bool = True,
      timeout_s: float = 30.0,
      base_dir: str = "",
      board_path: str = "",
  ) -> dict[str, Any]:
    r"""Writes a file directly into the Windows Allegro sandbox via `/write_file`.

    Args:
      path: Relative filename/path inside the active Allegro sandbox directory
        (or an absolute path strictly inside `C:\cad_pool\gemcad_sandboxes`).
      content: UTF-8 text content to write.
      content_b64: Optional base64-encoded binary payload (takes precedence over
        `content` when non-empty).
      overwrite: Whether to overwrite an existing file.
      timeout_s: RPC timeout in seconds.
      base_dir: Optional sandbox base directory for resolving relative paths.
      board_path: Optional active board path whose sandbox directory resolves
        relative paths (defaults to the session's active board path).

    Returns:
      Worker response dict with `status`, `path`, `skill_path`, and
      `bytes_written`.
    """
    payload: dict[str, Any] = {
        "path": path,
        "overwrite": bool(overwrite),
    }
    if base_dir and base_dir.strip():
      payload["base_dir"] = base_dir.strip()
    else:
      eff_brd = self._resolve_active_board_path(board_path)
      if eff_brd:
        payload["board_path"] = eff_brd
    if content_b64:
      payload["content_b64"] = content_b64
    else:
      payload["content"] = content
    return self._rpc("POST", "/write_file", payload, timeout=timeout_s)

  def read_sandbox_file(
      self,
      path: str,
      as_base64: bool = False,
      max_bytes: int = 2_000_000,
      timeout_s: float = 30.0,
      base_dir: str = "",
      board_path: str = "",
  ) -> dict[str, Any]:
    r"""Reads a file directly from the Windows Allegro sandbox via `/read_file`.

    Args:
      path: Relative filename/path inside the active Allegro sandbox directory
        (or an absolute path strictly inside `C:\cad_pool\gemcad_sandboxes`).
      as_base64: When True, returns `content_b64` instead of UTF-8 `content`.
      max_bytes: Maximum number of bytes to read.
      timeout_s: RPC timeout in seconds.
      base_dir: Optional sandbox base directory for resolving relative paths.
      board_path: Optional active board path whose sandbox directory resolves
        relative paths (defaults to the session's active board path).

    Returns:
      Worker response dict with `status`, `path`, `size_bytes`, `truncated`,
      and `content` (or `content_b64`).
    """
    payload: dict[str, Any] = {
        "path": path,
        "as_base64": bool(as_base64),
        "max_bytes": int(max_bytes),
    }
    if base_dir and base_dir.strip():
      payload["base_dir"] = base_dir.strip()
    else:
      eff_brd = self._resolve_active_board_path(board_path)
      if eff_brd:
        payload["board_path"] = eff_brd
    return self._rpc(
        "POST",
        "/read_file",
        payload,
        timeout=timeout_s,
    )

  def _read_output_file_spec(
      self, spec: Mapping[str, Any], *, execution_ok: bool = True
  ) -> dict[str, Any]:
    """Reads a sandbox output file entry and optionally saves it locally."""
    rel_path = str(spec.get("path") or "").strip()
    save_local_path = str(spec.get("save_local_path") or "").strip()
    if "as_base64" in spec:
      as_b64 = bool(spec.get("as_base64"))
    else:
      as_b64 = bool(save_local_path)
    default_max = 25_000_000 if (as_b64 or save_local_path) else 2_000_000
    raw_max = spec.get("max_bytes")
    try:
      max_bytes = int(raw_max) if raw_max is not None else default_max
    except (TypeError, ValueError):
      max_bytes = default_max
    r_res = self.read_sandbox_file(
        path=rel_path,
        as_base64=as_b64,
        max_bytes=max_bytes,
        base_dir=str(spec.get("base_dir") or ""),
        board_path=str(spec.get("board_path") or ""),
    )
    if r_res.get("status") == "ok" and save_local_path:
      if as_b64 and "content_b64" in r_res:
        b64_payload = (
            str(r_res.get("content_b64") or "")
            if bool(spec.get("include_content_b64", False))
            else str(r_res.pop("content_b64", "") or "")
        )
        raw_bytes = base64.b64decode(b64_payload)
      else:
        raw_bytes = str(r_res.get("content") or "").encode("utf-8")
      if not execution_ok and not raw_bytes:
        r_res["skipped_save_on_error"] = True
        r_res["bytes_saved"] = 0
        r_res["note"] = (
            "Skipped writing 0-byte output to save_local_path because"
            " execution failed."
        )
      else:
        local_dest = os.path.expanduser(save_local_path)
        parent_dir = os.path.dirname(os.path.abspath(local_dest))
        if parent_dir:
          os.makedirs(parent_dir, exist_ok=True)
        pathlib.Path(local_dest).write_bytes(raw_bytes)
        r_res["saved_local_path"] = local_dest
        r_res["bytes_saved"] = len(raw_bytes)
    return r_res

  def _attach_output_files(
      self,
      result_dict: dict[str, Any],
      read_specs: Sequence[Mapping[str, Any]],
      *,
      explicit_board_path: str = "",
  ) -> dict[str, Any]:
    """Pulls `read_output_files_json` entries using result `work_dir` or board sandbox."""
    if not read_specs or result_dict.get("status") == "in_progress":
      return result_dict
    exec_ok = bool(result_dict.get("ok") and result_dict.get("status") == "ok")
    res_work_dir = str(result_dict.get("work_dir") or "").strip()
    res_board_path = str(
        explicit_board_path
        or result_dict.get("working_board_path")
        or result_dict.get("board_path")
        or result_dict.get("active_board_path")
        or ""
    ).strip()
    output_files: dict[str, Any] = {}
    for spec in read_specs:
      eff_spec = dict(spec)
      if res_board_path and not eff_spec.get("board_path"):
        eff_spec["board_path"] = res_board_path
      if res_work_dir and not str(eff_spec.get("base_dir") or "").strip():
        work_spec = dict(eff_spec)
        work_spec["base_dir"] = res_work_dir
        r_out = self._read_output_file_spec(work_spec, execution_ok=exec_ok)
        if r_out.get("status") != "ok" and r_out.get("error_code") in (
            "file_not_found",
            "sandbox_path_violation",
        ):
          r_out = self._read_output_file_spec(eff_spec, execution_ok=exec_ok)
      else:
        r_out = self._read_output_file_spec(eff_spec, execution_ok=exec_ok)
      output_files[str(spec["path"])] = r_out
    result_dict["output_files"] = output_files
    failed_outputs = [
        (path_key, entry)
        for path_key, entry in output_files.items()
        if not isinstance(entry, Mapping) or entry.get("status") != "ok"
    ]
    if failed_outputs:
      result_dict["missing_output_files"] = [p for p, _ in failed_outputs]
      existing_w = (
          list(result_dict.get("warnings"))
          if isinstance(result_dict.get("warnings"), list)
          else []
      )
      err_items: list[dict[str, Any]] = []
      work_dir_hint = f" (work_dir={res_work_dir!r})" if res_work_dir else ""
      for path_key, entry in failed_outputs:
        err_code = (
            str(entry.get("error_code") or "output_file_error")
            if isinstance(entry, Mapping)
            else "output_file_error"
        )
        err_msg = (
            str(entry.get("error") or err_code)
            if isinstance(entry, Mapping)
            else err_code
        )
        err_items.append(
            {"path": path_key, "error_code": err_code, "error": err_msg}
        )
        warn_msg = (
            f"read_output_files_json failed for {path_key!r}"
            f" ({err_code}): {err_msg}"
        )
        if work_dir_hint and err_code == "file_not_found":
          warn_msg += (
              " — verify the SKILL/CLI script wrote inside the active"
              f" sandbox{work_dir_hint} and closed the file handle."
          )
        if warn_msg not in existing_w:
          existing_w.append(warn_msg)
      result_dict["warnings"] = existing_w
      result_dict["output_file_errors"] = err_items
    return result_dict

  def allegro_run_batch_cli(
      self,
      batch_cli_tool: str,
      batch_cli_args: Sequence[str] | str | None = None,
      board_path: str = "",
      in_place: bool = False,
      allow_library_write: bool = False,
      log_file_path: str = "",
      timeout_s: float | None = None,
      extra_aux_files: Sequence[str] | None = None,
  ) -> dict[str, Any]:
    """Runs an allowlisted native Cadence batch CLI executable via the worker daemon.

    Allowlists only installed native Cadence batch executables under `CDSROOT`
    (`allegro`, `artwork`, `batch_drc`, `dbdoctor`, `extracta`, `gloss`,
    `idf_out`, `idx_out`, `ipc2581_out`, `ncroute`, `nctape`, `netrev`,
    `odb_out`, `report`, `route_automatic`, `router` / `specctra`,
    `spif_batch`, `techfile`, `uprev`). Never uses `shell=True` and runs on a
    lock-safe working copy by default unless `in_place=True` is explicitly
    passed.

    Args:
      batch_cli_tool: Allowlisted native Cadence batch CLI name (e.g.
        `'dbdoctor'`, `'spif_batch'`, `'route_automatic'`, `'router'`,
        `'extracta'`, `'gloss'`).
      batch_cli_args: Explicit list of CLI argument strings (or JSON array
        string). Use `{board}` to reference the resolved working-copy or
        in-place board path.
      board_path: Optional explicit Windows `.brd`/`.mcm`/`.sip` path (defaults
        to the active session board).
      in_place: When False (default), runs against a lock-safe working copy so a
        locked live `.brd` is never mutated. Set True only to mutate an unlocked
        board in place.
      allow_library_write: Must be explicitly True before `in_place=True` can
        write inside a protected central Cadence library root.
      log_file_path: Optional relative or absolute log file path to tail into
        `log_tail`.
      timeout_s: Optional bounded execution timeout in seconds (defaults to
        240s, strictly below the 300s MCP watchdog).
      extra_aux_files: Optional sequence of Windows sandbox file paths to copy
        into the batch CLI working directory before execution.

    Returns:
      Structured dict with `status`, `ok`, `exit_code`, `timed_out`,
      `working_copy_used`, `working_board_path`, `board_updated`,
      `snapshot_cache_invalidated`, `stdout_tail`, `stderr_tail`, and
      `log_tail`.
    """
    chk = validate_batch_cli_tool(batch_cli_tool)
    if not chk["ok"]:
      return {"status": "error", **chk}
    parsed_args, args_err = _parse_batch_cli_args(batch_cli_args)
    if args_err or parsed_args is None:
      return {
          "status": "error",
          "ok": False,
          "error_code": "invalid_batch_cli_args",
          "error": args_err or "Invalid batch_cli_args.",
      }
    non_int_err = validate_batch_cli_non_interactive_args(
        chk["tool"], parsed_args
    )
    if non_int_err is not None:
      return non_int_err
    eff_timeout = _resolve_bounded_timeout(
        timeout_s, DEFAULT_BATCH_CLI_TIMEOUT_S
    )
    eff_board = self._resolve_active_board_path(board_path)
    rpc_body: dict[str, Any] = {
        "action": "run_batch_cli",
        "tool": chk["tool"],
        "args": parsed_args,
        "in_place": bool(in_place),
        "allow_library_write": bool(allow_library_write),
        "timeout_s": eff_timeout,
    }
    if eff_board:
      rpc_body["board_path"] = eff_board
    if log_file_path and str(log_file_path).strip():
      rpc_body["log_file_path"] = str(log_file_path).strip()
    if extra_aux_files:
      aux_paths = [str(p).strip() for p in extra_aux_files if str(p).strip()]
      if aux_paths:
        rpc_body["extra_aux_files"] = aux_paths
    return self._rpc("POST", "/rpc", rpc_body)

  def allegro_execute_skill(
      self,
      skill_code: str = "",
      mutating: bool = True,
      timeout_s: float | None = None,
      include_board_summary: bool = False,
      run_drc: bool = False,
      auxiliary_files_json: str = "",
      read_output_files_json: str = "",
      allow_library_write: bool = False,
      extra_library_paths_json: str = "",
      use_safe_mode: bool = True,
      batch_cli_tool: str = "",
      batch_cli_args: list[str] | str | None = None,
      in_place: bool = False,
      log_file_path: str = "",
      board_path: str = "",
      job_id: str = "",
      cancel_job_id: str = "",
      dry_run: bool = False,
      rollback_on_new_drc: bool = False,
  ) -> dict[str, Any]:
    """Validates and evaluates native Cadence Allegro `axl*` SKILL code with transactional rollback.

    Args:
      skill_code: Native SKILL expression/`let`/`progn` block (may be empty when
        only transferring sandbox files or running `batch_cli_tool`).
      mutating: Wrap in `axlDBTransactionStart/Commit/Rollback` and save on
        success.
      timeout_s: Execution timeout in seconds (default 180s SKILL / 240s CLI).
      include_board_summary: Run board summary + 2D PNG render after execution.
      run_drc: Run `axlDRCUpdate(t)` before saving when `mutating=True`.
      auxiliary_files_json: JSON `{relative_path: content}` or list of `{path,
        content|content_b64}` entries staged into the Windows sandbox.
      read_output_files_json: JSON list of sandbox-relative paths or `{path,
        as_base64, save_local_path}` dicts to pull after execution.
      allow_library_write: Explicit opt-in required to write into central
        Cadence libraries (`CDS_LIB`/`CDS_SITE`/`ee/cds`); default False keeps
        them read-only via `local_lib`.
      extra_library_paths_json: JSON list of Windows library dirs prepended to
        `psmpath`/`padpath`.
      use_safe_mode: Run `allegro.exe -nograph -safe` (default True) to avoid
        interactive `allegro.ilinit` hangs.
      batch_cli_tool: Optional allowlisted native batch CLI (`allegro`,
        `artwork`, `batch_drc`, `dbdoctor`, `extracta`, `gloss`, `idf_out`,
        `idx_out`, `ipc2581_out`, `ncroute`, `nctape`, `netrev`, `odb_out`,
        `report`, `route_automatic`, `router`, `specctra`, `spif_batch`,
        `techfile`, `uprev`).
      batch_cli_args: List/JSON array of CLI args (`{board}` expands to active
        working-copy board path).
      in_place: With `batch_cli_tool`, mutate unlocked `.brd` in place instead
        of a working copy.
      log_file_path: Optional log path to tail for `batch_cli_tool`.
      board_path: Optional Windows `.brd`/`.mcm`/`.sip` path override.
      job_id: Optional async resident SKILL or batch CLI (`cli_*`) `job_id` to
        poll for completion.
      cancel_job_id: Optional async resident SKILL or batch CLI (`cli_*`)
        `job_id` to cancel cleanly.
      dry_run: Execute inside an Allegro DB transaction (running `axlDRCUpdate`
        if `run_drc=True`) and always roll back without saving. Returns
        `ok=True`, `rolled_back=True`, `dry_run=True`, and `drc_before` /
        `drc_after` / `drc_delta`.
      rollback_on_new_drc: When `mutating=True` (and not `dry_run`), run
        `axlDRCUpdate(t)` before committing and roll back without saving if
        active DRCs increase (`drc_after > drc_before`). Returns
        `rolled_back=True`, `rollback_reason="new_drc_introduced"`, and DRC
        counts.

    Returns:
      Execution result dictionary with stdout, stderr, transaction state, and
      requested output files or board summary.
    """
    clean_cancel_id = str(cancel_job_id or "").strip()
    if clean_cancel_id:
      return self._rpc(
          "POST",
          "/rpc",
          {"action": "eval_skill", "cancel_job_id": clean_cancel_id},
      )
    clean_poll_id = str(job_id or "").strip()
    if clean_poll_id:
      poll_body: dict[str, Any] = {
          "action": "eval_skill",
          "job_id": clean_poll_id,
      }
      if timeout_s is not None:
        poll_body["wait_s"] = max(0.0, min(30.0, float(timeout_s)))
      poll_res = self._rpc("POST", "/rpc", poll_body)
      poll_res = self._save_viewport_png(poll_res, "skill")
      if (
          read_output_files_json
          and read_output_files_json.strip()
          and isinstance(poll_res, dict)
          and poll_res.get("status") != "in_progress"
      ):
        try:
          parsed_poll_reads = json.loads(read_output_files_json)
        except ValueError:
          parsed_poll_reads = []
        poll_read_specs: list[dict[str, Any]] = []
        if isinstance(parsed_poll_reads, list):
          for entry in parsed_poll_reads:
            if isinstance(entry, str) and entry.strip():
              poll_read_specs.append({"path": entry.strip()})
            elif (
                isinstance(entry, Mapping)
                and str(entry.get("path") or "").strip()
            ):
              spec_copy = dict(entry)
              spec_copy["path"] = str(entry.get("path") or "").strip()
              poll_read_specs.append(spec_copy)
        if poll_read_specs:
          poll_res = AllegroStatefulSession._attach_output_files(
              self, poll_res, poll_read_specs, explicit_board_path=board_path
          )
      return poll_res

    preflight_err = preflight_allegro_skill_call(
        skill_code=skill_code,
        batch_cli_tool=batch_cli_tool,
        batch_cli_args=batch_cli_args,
        auxiliary_files_json=auxiliary_files_json,
        read_output_files_json=read_output_files_json,
        extra_library_paths_json=extra_library_paths_json,
    )
    if preflight_err is not None:
      return preflight_err
    if rollback_on_new_drc and not mutating:
      return {
          "status": "error",
          "ok": False,
          "error_code": "validation_error",
          "error": (
              "`rollback_on_new_drc=True` requires `mutating=True` (use"
              " `dry_run=True` for non-persisting speculative checks)."
          ),
      }
    if (dry_run or rollback_on_new_drc) and (skill_code or "").strip():
      tx_mode = "dry_run=True" if dry_run else "rollback_on_new_drc=True"
      dry_safety = check_skill_dry_run_safety(skill_code, mode=tx_mode)
      if not dry_safety["ok"]:
        return {
            "status": "error",
            "ok": False,
            "error_code": (
                "blocked_save_or_open_in_dry_run"
                if dry_run
                else "blocked_save_or_open_in_transaction"
            ),
            "forbidden_calls": dry_safety["forbidden_calls"],
            "error": dry_safety["error"],
        }

    eff_exec_board = self._resolve_active_board_path(board_path)
    written_files: list[dict[str, Any]] = []
    if auxiliary_files_json and auxiliary_files_json.strip():
      try:
        parsed_aux = json.loads(auxiliary_files_json)
      except ValueError as exc:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_auxiliary_files_json",
            "error": f"Invalid auxiliary_files_json: {exc}",
        }
      aux_items: list[dict[str, Any]] = []
      if isinstance(parsed_aux, Mapping):
        for rel_path, raw_content in parsed_aux.items():
          aux_items.append({"path": str(rel_path), "content": str(raw_content)})
      elif isinstance(parsed_aux, list):
        for entry in parsed_aux:
          if isinstance(entry, Mapping) and entry.get("path"):
            aux_items.append(dict(entry))
      else:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_auxiliary_files_json",
            "error": (
                "auxiliary_files_json must be a JSON object mapping"
                " {path: content} or a list of {path, content} objects."
            ),
        }
      needs_board_for_aux = any(
          not str(it.get("base_dir") or "").strip()
          and not str(it.get("board_path") or "").strip()
          for it in aux_items
      )
      skill_needs_board = bool((skill_code or "").strip()) and (
          skill_requires_active_board(skill_code)
      )
      if needs_board_for_aux and not eff_exec_board:
        try:
          h_res = self._rpc("GET", "/health", timeout=2.0)
        except Exception:  # pylint: disable=broad-exception-caught
          h_res = {}
        if isinstance(h_res, Mapping):
          res_worker = h_res.get("resident_worker")
          res_brd = (
              res_worker.get("board_path")
              if isinstance(res_worker, Mapping)
              else ""
          )
          for cand_brd in (
              h_res.get("active_board_path"),
              h_res.get("last_valid_board_path"),
              res_brd,
          ):
            cand_s = str(cand_brd or "").strip()
            if cand_s and ("\\" in cand_s or "/" in cand_s):
              eff_exec_board = cand_s
              self._active_board = cand_s
              break
      if (
          needs_board_for_aux
          and not eff_exec_board
          and skill_needs_board
          and not (batch_cli_tool and str(batch_cli_tool).strip())
      ):
        return {
            "status": "error",
            "ok": False,
            "error_code": "no_active_board",
            "error": (
                "No active Allegro board is resolved; skipped staging"
                " `auxiliary_files_json` into fallback sandbox."
            ),
            "remediation": (
                "Open or stage a board first via"
                " `allegro_attach_or_open_board(...)` or"
                " `allegro_new_or_open_board(...)`, or pass `board_path`"
                " explicitly to `allegro_execute_skill(board_path='...')`."
            ),
        }
      for item in aux_items:
        w_res = self.write_sandbox_file(
            path=str(item.get("path") or ""),
            content=str(item.get("content") or ""),
            content_b64=str(item.get("content_b64") or ""),
            overwrite=bool(item.get("overwrite", True)),
            base_dir=str(item.get("base_dir") or ""),
            board_path=str(
                item.get("board_path") or eff_exec_board or board_path or ""
            ),
        )
        if w_res.get("status") != "ok":
          return {
              "status": "error",
              "ok": False,
              "error_code": w_res.get("error_code", "sandbox_write_failed"),
              "error": w_res.get("error") or "Sandbox file write failed.",
              "written_files": written_files,
              "failed_file": item.get("path"),
          }
        written_files.append(w_res)

    read_specs: list[dict[str, Any]] = []
    if read_output_files_json and read_output_files_json.strip():
      try:
        parsed_reads = json.loads(read_output_files_json)
      except ValueError as exc:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_read_output_files_json",
            "error": f"Invalid read_output_files_json: {exc}",
            "written_files": written_files,
        }
      if not isinstance(parsed_reads, list):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_read_output_files_json",
            "error": (
                "read_output_files_json must be a JSON list of file paths or"
                ' {"path": ..., "as_base64": ..., "save_local_path": ...}'
                " objects."
            ),
            "written_files": written_files,
        }
      for entry in parsed_reads:
        if isinstance(entry, str):
          if entry.strip():
            read_specs.append({"path": entry.strip()})
        elif isinstance(entry, Mapping):
          entry_path = str(entry.get("path") or "").strip()
          if not entry_path:
            return {
                "status": "error",
                "ok": False,
                "error_code": "invalid_read_output_files_json",
                "error": (
                    "Each dict entry in read_output_files_json must include a"
                    " non-empty 'path'."
                ),
                "written_files": written_files,
            }
          spec_copy = dict(entry)
          spec_copy["path"] = entry_path
          read_specs.append(spec_copy)
        else:
          return {
              "status": "error",
              "ok": False,
              "error_code": "invalid_read_output_files_json",
              "error": (
                  "read_output_files_json entries must be strings or"
                  ' {"path": ...} dicts.'
              ),
              "written_files": written_files,
          }

    if batch_cli_tool and str(batch_cli_tool).strip():
      cli_kwargs: dict[str, Any] = {
          "batch_cli_tool": batch_cli_tool,
          "batch_cli_args": batch_cli_args,
          "board_path": board_path,
          "in_place": in_place,
          "allow_library_write": allow_library_write,
          "log_file_path": log_file_path,
          "timeout_s": timeout_s,
      }
      staged_aux = [
          str(w.get("path") or "").strip()
          for w in written_files
          if w.get("path")
      ]
      if staged_aux:
        cli_kwargs["extra_aux_files"] = staged_aux
      cli_res = self.allegro_run_batch_cli(**cli_kwargs)
      if written_files:
        cli_res["written_files"] = written_files
      return AllegroStatefulSession._attach_output_files(
          self, cli_res, read_specs, explicit_board_path=board_path
      )

    has_skill = bool((skill_code or "").strip())
    if not has_skill and (written_files or read_specs):
      res: dict[str, Any] = {
          "status": "ok",
          "ok": True,
          "written_files": written_files,
      }
      if read_specs:
        AllegroStatefulSession._attach_output_files(
            self, res, read_specs, explicit_board_path=board_path
        )
        out_map = res.get("output_files") or {}
        ok_count = sum(
            1
            for entry in out_map.values()
            if isinstance(entry, Mapping) and entry.get("status") == "ok"
        )
        fail_entries = [
            (path_key, entry)
            for path_key, entry in out_map.items()
            if isinstance(entry, Mapping) and entry.get("status") != "ok"
        ]
        if fail_entries and not written_files:
          first_path, first_err = fail_entries[0]
          first_code = str(first_err.get("error_code") or "output_file_error")
          first_msg = str(
              first_err.get("error") or f"Failed to read {first_path!r}."
          )
          if ok_count == 0:
            res["status"] = "error"
            res["ok"] = False
            res["error_code"] = first_code
            res["error"] = first_msg
            if (
                first_code == "file_not_found"
                and not getattr(self, "_active_board", "")
                and not str(board_path or "").strip()
            ):
              res["remediation"] = (
                  "No active Allegro board is attached in this session (read"
                  " defaulted to the fallback files sandbox). Pass"
                  " board_path='C:\\\\...\\\\board.brd' or"
                  " base_dir='C:\\\\cad_pool\\\\gemcad_sandboxes\\\\...' in"
                  " read_output_files_json."
              )
          else:
            res["status"] = "partial_ok"
      return res

    lint = check_skill_parentheses_and_syntax(skill_code)
    if not lint["ok"]:
      return {
          "status": "lint_failed",
          "ok": False,
          "error": (
              str(lint.get("error") or "").strip()
              or "SKILL static syntax/parenthesis validation failed."
          ),
          "lint": lint,
          **({"written_files": written_files} if written_files else {}),
      }
    safety = check_skill_non_interactive_safety(skill_code)
    if not safety["ok"]:
      return {
          "status": "error",
          "ok": False,
          "preflight_lint_failed": True,
          "error_code": "blocked_interactive_skill",
          "blocking_calls": safety["blocking_calls"],
          "lint": lint,
          "error": safety["error"],
          **({"written_files": written_files} if written_files else {}),
      }
    extra_lib_paths: list[str] = []
    if extra_library_paths_json and extra_library_paths_json.strip():
      try:
        parsed_extra = json.loads(extra_library_paths_json)
      except ValueError as exc:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_extra_library_paths_json",
            "error": f"Invalid extra_library_paths_json: {exc}",
        }
      if not isinstance(parsed_extra, list):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_extra_library_paths_json",
            "error": (
                "extra_library_paths_json must be a JSON list of directory"
                " paths."
            ),
        }
      extra_lib_paths = [str(p).strip() for p in parsed_extra if str(p).strip()]

    rpc_body: dict[str, Any] = {
        "action": "eval_skill",
        "expression": skill_code,
        "mutating": mutating,
        "include_board_summary": bool(include_board_summary),
        "run_drc": bool(run_drc),
        "allow_library_write": bool(allow_library_write),
        "use_safe_mode": bool(use_safe_mode),
        "timeout_s": _resolve_bounded_timeout(
            timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
        ),
    }
    if dry_run:
      rpc_body["dry_run"] = True
    if rollback_on_new_drc:
      rpc_body["rollback_on_new_drc"] = True
    if extra_lib_paths:
      rpc_body["extra_library_paths"] = extra_lib_paths
    if written_files:
      aux_dirs: list[str] = []
      seen_aux_dirs: set[str] = set()
      for w_rec in written_files:
        raw_wp = str(w_rec.get("skill_path") or w_rec.get("path") or "").strip()
        if not raw_wp:
          continue
        parent_dir = raw_wp.replace("\\", "/").rsplit("/", 1)[0]
        if parent_dir and parent_dir.lower() not in seen_aux_dirs:
          seen_aux_dirs.add(parent_dir.lower())
          aux_dirs.append(parent_dir)
      if aux_dirs:
        rpc_body["extra_skill_dirs"] = aux_dirs
    if str(getattr(self, "_project_mode", "") or "") == "attach_live":
      rpc_body["prefer_live_gui"] = True
    active_brd = self._resolve_active_board_path(board_path)
    if active_brd:
      rpc_body["board_path"] = active_brd
    res = self._rpc("POST", "/rpc", rpc_body)
    if res.get("status") == "ok" and res.get("ok", True):
      res_brd = str(
          res.get("active_board_path") or res.get("board_path") or ""
      ).strip()
      if (
          res_brd
          and ("\\" in res_brd or "/" in res_brd)
          and (
              not getattr(self, "_active_board", "")
              or res.get("board_auto_recovered")
          )
      ):
        self._active_board = res_brd
    res["static_lint"] = lint
    lint_warnings = lint.get("warnings")
    merged_w = (
        list(res.get("warnings"))
        if isinstance(res.get("warnings"), list)
        else []
    )
    if isinstance(lint_warnings, list) and lint_warnings:
      for w_item in lint_warnings:
        msg = (
            str(w_item.get("message") or w_item)
            if isinstance(w_item, dict)
            else str(w_item)
        )
        if msg and msg not in merged_w:
          merged_w.append(msg)
    if (
        mutating
        and not dry_run
        and _ALLEGRO_CM_MUTATION_RE.search(skill_code or "")
    ):
      if _ALLEGRO_CM_MUTATION_WARNING not in merged_w:
        merged_w.append(_ALLEGRO_CM_MUTATION_WARNING)
    if merged_w:
      res["warnings"] = merged_w
    if written_files:
      res["written_files"] = written_files
    if (
        read_specs
        and isinstance(res, dict)
        and res.get("status") != "in_progress"
    ):
      AllegroStatefulSession._attach_output_files(
          self, res, read_specs, explicit_board_path=board_path
      )
    return self._save_viewport_png(res, "skill")

  def allegro_place_and_route_primitives(
      self,
      net_name: str = "GND",
      layer: str = "ETCH/TOP",
      trace_points_mm_json: str = "[]",
      trace_width_mm: float = 0.25,
      pour_outline_mm_json: str = "[]",
      dynamic_pour: bool = True,
  ) -> dict[str, Any]:
    """Creates DRC-aware routed traces (`axlDBCreatePath`) and/or copper pours (`axlDBCreateShape`) on `layer`.

    Args:
      net_name: Logical net name to create/attach (e.g. `'GND'`, `'VDD_3V3'`).
      layer: Target Allegro class/subclass (e.g. `'ETCH/TOP'`, `'ETCH/BOTTOM'`).
      trace_points_mm_json: JSON array of `[x_mm, y_mm]` waypoints for cline
        routing.
      trace_width_mm: Trace width in design units (`mm`).
      pour_outline_mm_json: Optional JSON array of closed `[x_mm, y_mm]` polygon
        vertices for a copper pour.
      dynamic_pour: Whether copper pour shape is dynamic (`t`) or static
        (`nil`).
    """
    pts = json.loads(trace_points_mm_json or "[]")
    pour_pts = json.loads(pour_outline_mm_json or "[]")
    stmts = [f'axlDBCreateNet("{net_name}")']
    if len(pts) >= 2:
      lines = []
      for idx in range(len(pts) - 1):
        xa, ya = float(pts[idx][0]), float(pts[idx][1])
        xb, yb = float(pts[idx + 1][0]), float(pts[idx + 1][1])
        w = float(trace_width_mm)
        lines.append(
            f"r_tr = axlPathStart(list({xa}:{ya}) {w}) "
            f"axlPathLine(r_tr {w} {xb}:{yb}) "
            f'axlDBCreatePath(r_tr "{layer}" "{net_name}")'
        )
      stmts.append("let((r_tr) " + " ".join(lines) + ")")
    if len(pour_pts) >= 3:
      closed = list(pour_pts)
      if closed[0] != closed[-1]:
        closed.append(closed[0])
      x0, y0 = float(closed[0][0]), float(closed[0][1])
      plines = [f"r_sh = axlPathStart(list({x0}:{y0}))"]
      for px, py in closed[1:]:
        plines.append(f"axlPathLine(r_sh 0.0 {float(px)}:{float(py)})")
      dyn_tok = "t" if dynamic_pour else "nil"
      plines.append(f'axlDBCreateShape(r_sh {dyn_tok} "{layer}" "{net_name}")')
      stmts.append("let((r_sh) " + " ".join(plines) + ")")
    rpc_body: dict[str, Any] = {
        "action": "eval_skill",
        "expression": "\n".join(stmts),
        "mutating": True,
        "timeout_s": _resolve_bounded_timeout(
            None, DEFAULT_BATCH_SKILL_TIMEOUT_S
        ),
    }
    active_brd = self._resolve_active_board_path()
    if active_brd:
      rpc_body["board_path"] = active_brd
    res = self._rpc("POST", "/rpc", rpc_body)
    return self._save_viewport_png(res, "route")

  def allegro_control_viewport_and_render(
      self,
      preset: str = "all_etch",
  ) -> dict[str, Any]:
    """Renders an updated board & DRC inspection PNG (`preset` in `'all_etch'`, `'top'`, `'bottom'`).

    Args:
      preset: Layer visibility preset label for the inspection render.
    """
    rpc_body: dict[str, Any] = {
        "action": "eval_skill",
        "expression": f'"{preset}"',
        "mutating": False,
        "timeout_s": _resolve_bounded_timeout(None, DEFAULT_INSPECT_TIMEOUT_S),
    }
    active_brd = self._resolve_active_board_path()
    if active_brd:
      rpc_body["board_path"] = active_brd
    res = self._rpc("POST", "/rpc", rpc_body)
    return self._save_viewport_png(res, f"view_{preset}")

  def allegro_libraries(
      self,
      action: str = "discover",
      query: str = "",
      kind: str = "all",
      extra_library_paths_json: str = "",
      packaged_netlist_dir: str = "",
      board_path: str = "",
      max_results: int = 30,
      timeout_s: float | None = None,
      allow_library_write: bool = False,
  ) -> dict[str, Any]:
    """Discovers/searches local Cadence libraries (read-only by default) and imports Packager-XL netlists (`netrev.exe`).

    Args:
      action: `'discover'` (default — inspects `CDS_SITE`, `CDS_LIB`, configured
        library roots, `pcbenv/env` `psmpath`/`padpath`/`devpath`/`steppath`,
        Git branch status, and the writable `local_lib` sandbox overlay),
        `'search'` (searches footprints `.psm`/`.dra`, padstacks `.pad`, devices
        `.txt`, and `cdslib` cells/`part.ptf`), or `'import_netlist'` (runs
        `netrev.exe -u -y 1 -z` against the active board using discovered
        library paths).
      query: Search string for `action='search'` (space-separated tokens, e.g.
        `'bga 0402'` or a part number).
      kind: Filter for `action='search'`: `'all'`, `'footprint'`, `'padstack'`,
        `'part'`, or `'device'`.
      extra_library_paths_json: Optional JSON list of additional Windows library
        directories to include ahead of default search paths.
      packaged_netlist_dir: Windows directory containing Packager-XL `pst*.dat`
        files for `action='import_netlist'`.
      board_path: Optional explicit Windows board path (defaults to the active
        session board).
      max_results: Maximum search hits returned (1..200, default 30).
      timeout_s: Optional execution timeout in seconds for `import_netlist`.
      allow_library_write: Must be explicitly set True (after user confirmation)
        before `action='import_netlist'` writes to a board inside a protected
        central/released Cadence library root.

    Returns:
      Dictionary with discovered Cadence library paths/write policy, search
      matches, or `netrev.exe` import status and diagnostics.
    """
    eff_action = (action or "discover").strip().lower() or "discover"
    if eff_action not in ("discover", "search", "import_netlist"):
      return {
          "status": "error",
          "ok": False,
          "error": (
              f"Unsupported action {action!r}. Expected 'discover', 'search',"
              " or 'import_netlist'."
          ),
      }
    extra_paths: list[str] = []
    if extra_library_paths_json and extra_library_paths_json.strip():
      try:
        parsed_extra = json.loads(extra_library_paths_json)
      except ValueError as exc:
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_extra_library_paths_json",
            "error": f"Invalid extra_library_paths_json: {exc}",
        }
      if not isinstance(parsed_extra, list):
        return {
            "status": "error",
            "ok": False,
            "error_code": "invalid_extra_library_paths_json",
            "error": (
                "extra_library_paths_json must be a JSON list of directory"
                " paths."
            ),
        }
      extra_paths = [str(p).strip() for p in parsed_extra if str(p).strip()]
    eff_board = self._resolve_active_board_path(board_path)
    rpc_body: dict[str, Any] = {
        "action": "libraries",
        "sub_action": eff_action,
        "query": query,
        "kind": kind,
        "max_results": int(max_results or 30),
        "packaged_netlist_dir": packaged_netlist_dir,
        "allow_library_write": bool(allow_library_write),
        "timeout_s": _resolve_bounded_timeout(
            timeout_s, DEFAULT_BATCH_SKILL_TIMEOUT_S
        ),
    }
    if extra_paths:
      rpc_body["extra_library_paths"] = extra_paths
    if eff_board:
      rpc_body["board_path"] = eff_board
    return self._rpc("POST", "/rpc", rpc_body)

  def allegro_export_ecad_mcad_package(
      self,
      local_export_dir: str = "",
      board_path: str = "",
      timeout_s: float | None = None,
      require_step: bool = False,
  ) -> dict[str, Any]:
    """Exports 3D ISO-10303 `.STEP` (`AP214`) + ProSTEP `.IDX` baseline + `release_manifest.json` for MCAD / Agile PLM.

    Args:
      local_export_dir: Optional Linux directory where exported `.stp` and
        `release_manifest.json` are copied.
      board_path: Optional explicit Windows `.brd`/`.mcm`/`.sip` path to export
        (defaults to the active session board).
      timeout_s: Optional execution timeout in seconds (defaults to bounded 240s
        watchdog).
      require_step: When True, marks `ok=False` if `.stp` export fails even when
        `.idx` or `.brd` artifacts succeed.
    """
    eff_board = self._resolve_active_board_path(board_path)
    rpc_body: dict[str, Any] = {
        "action": "export_ecad_mcad",
        "timeout_s": _resolve_bounded_timeout(
            timeout_s, DEFAULT_EXPORT_TIMEOUT_S
        ),
    }
    if require_step:
      rpc_body["require_step"] = True
    if eff_board:
      rpc_body["board_path"] = eff_board
    res = self._rpc("POST", "/rpc", rpc_body)
    if (
        res.get("status") == "ok"
        and "step_exit_code" in res
        and res.get("step_exit_code") != 0
        and not str(res.get("step_path") or "").strip()
    ):
      step_rc = res.get("step_exit_code")
      step_log = str(res.get("step_log_tail") or "").strip()
      step_low = step_log.lower()
      legacy_disabled = (
          "legacy step export is disabled" in step_low
          or "3dx canvas" in step_low
          or "3d/3dx canvas" in step_low
      )
      res["step_export_ok"] = False
      if legacy_disabled:
        warn = (
            "Cadence SPB 24.1 disabled legacy step_out.exe"
            f" (exit_code={step_rc}): "
            + (step_log or "Use 3D/3DX Canvas Export.")
        )
        res.setdefault(
            "remediation",
            "Cadence SPB 24.1 disables legacy CLI step_out.exe (and -nograph"
            " batch cannot open 3DX Canvas). Attach a live desktop Allegro"
            " session via allegro_attach_or_open_board(mode='attach_live',"
            " install_live_bridge=True) so allegro_export_ecad_mcad_package can"
            " run 3d_export in the GUI, export 3D STEP via Allegro 3D/3DX"
            " Canvas Export, or use the exported ProSTEP `.idx` / IDF-IDX"
            " fallback.",
        )
      else:
        warn = (
            f"Cadence step_out.exe failed (exit_code={step_rc}) and did not"
            " produce a .stp file"
            + (f": {step_log}" if step_log else ".")
        )
        res.setdefault(
            "remediation",
            "Inspect step_log_tail for step_out.exe errors, try Allegro"
            " 3D/3DX Canvas Export (`axlShell` / 3D Canvas), or use the"
            " exported ProSTEP `.idx` / IDF-IDX fallback.",
        )
      res.setdefault("step_export_warning", warn)
      warnings = list(res.get("warnings") or [])
      if warn not in warnings:
        warnings.append(warn)
      res["warnings"] = warnings
      has_other = bool(
          res.get("idx_path")
          or res.get("idx_bytes_b64")
          or res.get("native_board_path")
          or res.get("native_board_bytes_b64")
      )
      res["status"] = "partial_ok" if has_other else "error"
      if require_step or not has_other:
        res["ok"] = False
        res.setdefault("error", warn)
    if res.get("status") not in ("ok", "partial_ok"):
      res.setdefault(
          "remediation",
          "Open or stage a board first via allegro_new_or_open_board(...) or"
          " allegro_attach_or_open_board(...), or pass board_path explicitly.",
      )
      return res
    if res.get("native_board_path"):
      self._active_board = str(res["native_board_path"])
    out_dir = local_export_dir.strip() or os.path.join(
        self.scratch_dir, "ecad_mcad_export"
    )
    os.makedirs(out_dir, exist_ok=True)
    raw_nb = str(res.get("native_board_path") or "board.brd").replace("\\", "/")
    stem = pathlib.Path(raw_nb).stem
    brd_b64 = str(res.pop("native_board_bytes_b64", "") or "")
    if brd_b64:
      local_brd = os.path.join(out_dir, f"{stem}.brd")
      pathlib.Path(local_brd).write_bytes(base64.b64decode(brd_b64))
      res["local_native_board_path"] = local_brd
    idx_b64 = str(res.pop("idx_bytes_b64", "") or "")
    if idx_b64:
      local_idx = os.path.join(out_dir, f"{stem}_baseline.idx")
      pathlib.Path(local_idx).write_bytes(base64.b64decode(idx_b64))
      res["local_idx_path"] = local_idx
    step_b64 = str(res.pop("step_bytes_b64", "") or "")
    if step_b64:
      local_stp = os.path.join(out_dir, f"{stem}.stp")
      pathlib.Path(local_stp).write_bytes(base64.b64decode(step_b64))
      res["local_step_path"] = local_stp
    local_manifest = os.path.join(out_dir, "release_manifest.json")
    pathlib.Path(local_manifest).write_text(
        json.dumps(res, indent=2), encoding="utf-8"
    )
    res["local_manifest_path"] = local_manifest
    return res


def build_allegro_customization_spec(
    session: AllegroStatefulSession,
) -> Any:
  """Wraps `AllegroStatefulSession` methods into a Antigravity `CustomizationSpec`."""
  tools: list[Callable[..., Any]] = [
      session.allegro_session_info,
      session.allegro_entitlement_audit,
      session.allegro_new_or_open_board,
      session.allegro_inspect_board_and_stackup,
      session.allegro_query_drc_and_dfm,
      session.allegro_execute_skill,
      session.allegro_place_and_route_primitives,
      session.allegro_control_viewport_and_render,
      session.allegro_libraries,
      session.allegro_export_ecad_mcad_package,
  ]
  logging.info("Registered %d stateful Cadence Allegro tools.", len(tools))
  spec_cls = (
      types.CustomizationSpec
      if types is not None
      else _FallbackCustomizationSpec
  )
  return spec_cls(
      provider_name="allegro",
      tools=tools,
      strict_argument_validation=False,
      function_call_timeout_seconds=_resolve_function_call_timeout_seconds(
          3600
      ),
  )
