"""Cloud-native PTC Onshape Enterprise 14-tool adapter for GemCAD.

Wraps `tool_harness/onshape_stateful_tools.py` (`OnshapeStatefulSession`)
behind the `registry.EngineeringAdapter` protocol so interactive Antigravity sessions
on Linux Cloudtop, macOS, and Windows can drive Google Onshape Enterprise
(`cad.onshape.com`, `cad.onshape.com`, `cad.onshape.com`,
`cad.onshape.com`, `cad.onshape.com`) over HTTPS with
zero Windows desktop bridge or FlexLM tunnel required.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import importlib
import importlib.util
import inspect
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

import adapter_protocol
import registry
import secret_store
from cad_checks import script_preflight
from tool_harness import onshape_stateful_tools as _static_onshape_tools

ADAPTER_NAME = "onshape"
ADAPTER_DISPLAY_NAME = (
    "PTC Onshape Enterprise (Cloud-Native CAD, FeatureScript & Assemblies)"
)
DEFAULT_IDLE_RELEASE_S = 1800.0
_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_RAW_API_404_REMINDER = (
    "Prefer the typed Onshape tools (`onshape_manage_variables`,"
    " `onshape_create_native_features`, `onshape_assembly_inspect_and_edit`,"
    " `onshape_inspect_brep_and_metadata`,"
    " `onshape_list_documents_and_elements`) before guessing raw REST"
    " endpoints, and verify document/workspace/element IDs via"
    " `onshape_list_documents_and_elements`."
)


def _mkdir_owner_only(path: str, *, allow_fallback: bool = True) -> str:
  """Creates and verifies an owner-only (`0700`) non-symlink directory."""
  return registry.ensure_owner_only_dir(
      path,
      fallback_prefix="gemcad_onshape_sessions_",
      allow_fallback=allow_fallback,
  )


def _is_inside_plugin_root(candidate: str) -> bool:
  """Returns True when `candidate` equals or resides inside `PLUGIN_ROOT`."""
  cand_norm = os.path.normcase(os.path.realpath(candidate))
  for root_env in ("PLUGIN_ROOT", "GEMCAD_PLUGIN_ROOT"):
    root_val = os.environ.get(root_env, "").strip()
    if not root_val:
      continue
    root_norm = os.path.normcase(os.path.realpath(os.path.expanduser(root_val)))
    try:
      if os.path.commonpath([cand_norm, root_norm]) == root_norm:
        return True
    except ValueError:
      continue
  return False


def _resolve_explicit_data_dir() -> str:
  """Returns the first configured plugin data dir strictly outside `PLUGIN_ROOT`."""
  for env_key in ("GEMCAD_DATA_DIR", "ANTIGRAVITY_PLUGIN_DATA", "PLUGIN_DATA"):
    raw = os.environ.get(env_key, "").strip()
    if not raw:
      continue
    expanded = os.path.abspath(os.path.expanduser(raw))
    if not _is_inside_plugin_root(expanded):
      return expanded
  return ""


def resolve_onshape_sessions_root() -> str:
  """Returns a deterministic owner-only (`0700`) per-user Onshape scratch dir."""
  explicit_dir = os.environ.get("GEMCAD_ONSHAPE_SESSIONS_DIR", "").strip()
  if explicit_dir:
    resolved = os.path.abspath(os.path.expanduser(explicit_dir))
    return _mkdir_owner_only(resolved)

  data_dir = _resolve_explicit_data_dir()
  if data_dir:
    return _mkdir_owner_only(os.path.join(data_dir, "onshape_sessions"))

  uid_raw = (
      str(os.getuid())
      if hasattr(os, "getuid")
      else (os.environ.get("USERNAME") or os.environ.get("USER") or "default")
  )
  uid_tag = _SAFE_ID_RE.sub("_", uid_raw).strip("_") or "default"
  test_tmpdir = os.environ.get("TEST_TMPDIR", "").strip()
  if test_tmpdir:
    root = os.path.abspath(
        os.path.join(test_tmpdir, f"gemcad_onshape_sessions_{uid_tag}")
    )
    return _mkdir_owner_only(root)

  cache_sessions = os.path.abspath(
      os.path.join(
          os.path.expanduser("~"), ".cache", "gemcad", "onshape_sessions"
      )
  )
  try:
    _mkdir_owner_only(cache_sessions, allow_fallback=False)
    if os.access(cache_sessions, os.W_OK):
      return cache_sessions
  except OSError:
    pass

  base_dir = "/tmp" if (os.name != "nt" and os.path.isdir("/tmp")) else tempfile.gettempdir()
  root = os.path.abspath(
      os.path.join(base_dir, f"gemcad_onshape_sessions_{uid_tag}")
  )
  return _mkdir_owner_only(root)


def discover_onshape_stateful_tools_path(
    explicit_path: str = "",
) -> pathlib.Path | None:
  """Locates `tool_harness/onshape_stateful_tools.py` across workspace/plugin."""
  explicit_cands: list[pathlib.Path] = []
  env_override = explicit_path or os.environ.get("GEMCAD_ONSHAPE_TOOLS_PATH", "")
  if env_override.strip():
    explicit_cands.append(pathlib.Path(env_override.strip()).expanduser())

  ws_cands: list[pathlib.Path] = []
  here_raw = pathlib.Path(__file__).parent
  ws_cands.append(here_raw / "tool_harness" / "onshape_stateful_tools.py")
  ws_cands.append(
      here_raw.parent / "tool_harness" / "onshape_stateful_tools.py"
  )
  cwd_cands: list[pathlib.Path] = []
  pwd_env = os.environ.get("PWD", "")
  if pwd_env:
    cwd_cands.append(pathlib.Path(pwd_env))
  try:
    cwd_cands.append(pathlib.Path(os.getcwd()))
  except OSError:
    pass
  for cwd_cand in cwd_cands:
    try:
      if not str(cwd_cand):
        continue
      for ancestor in (cwd_cand, *cwd_cand.parents):
        if ancestor.name == "google3":
          ws_cands.append(
              ancestor
              / "prototypes"
              / "projects"
              / "physical_engineering"
              / "tool_harness"
              / "onshape_stateful_tools.py"
          )
          break
    except OSError:
      pass

  here = pathlib.Path(__file__).resolve().parent
  ws_cands.append(here / "tool_harness" / "onshape_stateful_tools.py")
  ws_cands.append(here.parent / "tool_harness" / "onshape_stateful_tools.py")

  fallback_cands = [
      here / "onshape_stateful_tools.py",
      here / "runtime" / "onshape_stateful_tools.py",
      pathlib.Path.home()
      / ".gemini"
      / "config"
      / "plugins"
      / "gemcad"
      / "runtime"
      / "onshape_stateful_tools.py",
  ]
  head_path = (
      registry.PIPER_HEAD_TOOL_HARNESS_ROOT / "onshape_stateful_tools.py"
  )
  return registry.select_freshest_tool_path(
      explicit_cands, ws_cands, head_path, fallback_cands
  )


def load_onshape_stateful_tools_module(
    explicit_path: str = "",
    *,
    force_reload: bool = False,
) -> tuple[Any, str]:
  """Loads or reloads `onshape_stateful_tools` for Blaze or standalone MCP."""
  src_path = discover_onshape_stateful_tools_path(explicit_path)
  if (
      _static_onshape_tools is not None
      and not explicit_path
      and not force_reload
  ):
    mod_file = getattr(_static_onshape_tools, "__file__", "") or ""
    return _static_onshape_tools, str(src_path or mod_file)

  if src_path is not None and src_path.is_file():
    mod_name = "_gemcad_dynamic_onshape_stateful_tools"
    spec = importlib.util.spec_from_file_location(mod_name, str(src_path))
    if spec is not None and spec.loader is not None:
      module = importlib.util.module_from_spec(spec)
      sys.modules[mod_name] = module
      spec.loader.exec_module(module)
      return module, str(src_path)

  if _static_onshape_tools is not None:
    reloaded = (
        importlib.reload(_static_onshape_tools)
        if force_reload
        else _static_onshape_tools
    )
    return reloaded, getattr(reloaded, "__file__", "") or ""

  raise FileNotFoundError(
      "Could not locate `tool_harness/onshape_stateful_tools.py`."
  )


class OnshapeAdapter(adapter_protocol.ManagedSessionAdapterBase[Any]):
  """`EngineeringAdapter` exposing 14 cloud-native Onshape Enterprise tools."""

  def __init__(
      self,
      *,
      onshape_tools_path: str = "",
      base_url: str = "",
      creds_path: str = "",
      oauth_path: str = "",
      idle_release_s: float = DEFAULT_IDLE_RELEASE_S,
      scratch_root_override: str = "",
  ) -> None:
    self._explicit_tools_path = onshape_tools_path
    self._explicit_base_url = base_url.strip()
    self._explicit_creds_path = creds_path.strip()
    self._explicit_oauth_path = oauth_path.strip()
    if scratch_root_override:
      os.makedirs(scratch_root_override, exist_ok=True)
      self._scratch_root = os.path.abspath(scratch_root_override)
    else:
      self._scratch_root = resolve_onshape_sessions_root()

    self._mod, self._source_path = load_onshape_stateful_tools_module(
        self._explicit_tools_path
    )
    self._loaded_mtime = (
        os.path.getmtime(self._source_path)
        if self._source_path and os.path.isfile(self._source_path)
        else 0.0
    )
    self._init_managed_sessions(idle_release_s=idle_release_s)

  @property
  def name(self) -> str:
    return ADAPTER_NAME

  @property
  def display_name(self) -> str:
    if bool(getattr(self._mod, "_is_external_mode", lambda: False)()):
      return "PTC Onshape (Cloud-Native CAD, FeatureScript & Assemblies)"
    return ADAPTER_DISPLAY_NAME

  @property
  def description(self) -> str:
    if bool(getattr(self._mod, "_is_external_mode", lambda: False)()):
      return (
          "Cloud-native PTC Onshape CAD, Variable Studios, native parametric "
          "feature trees, FeatureScript, kinematic assemblies, shaded renders, "
          "and STEP/Parasolid/STL handoffs to CalculiX FEA & Blender."
      )
    return (
        "Cloud-native PTC Onshape Enterprise CAD, Variable Studios, native "
        "parametric feature trees, FeatureScript, kinematic assemblies, shaded "
        "renders, and STEP/Parasolid/STL handoffs to CalculiX FEA & Blender "
        "(zero Windows Cloudtop required)."
    )

  def _make_probe_session(self) -> Any:
    return self._mod.OnshapeStatefulSession(
        scratch_dir=os.path.join(self._scratch_root, "_schema_probe"),
        base_url=self._explicit_base_url,
        creds_path=self._explicit_creds_path,
        oauth_path=self._explicit_oauth_path,
    )

  def _iter_probe_tool_callables(
      self, probe: Any
  ) -> Sequence[tuple[str | None, Callable[..., Any]]]:
    spec = self._mod.build_onshape_customization_spec(probe)
    return [(None, fn) for fn in spec.tools]

  def _maybe_reload_if_stale(self) -> bool:
    if not self._source_path or not os.path.isfile(self._source_path):
      return False
    try:
      disk_mtime = os.path.getmtime(self._source_path)
    except OSError:
      return False
    if disk_mtime <= self._loaded_mtime:
      return False

    self._mod, self._source_path = load_onshape_stateful_tools_module(
        self._explicit_tools_path, force_reload=True
    )
    self._loaded_mtime = disk_mtime
    self._rebuild_tool_schemas()
    for managed in self._sessions.values():
      managed.session.__class__ = self._mod.OnshapeStatefulSession
    return True

  def _conversation_scratch_dir(self, conversation_id: str) -> str:
    return _mkdir_owner_only(
        self._conversation_subdir(
            self._scratch_root, conversation_id, max_len=64, create=False
        )
    )

  def _make_session(self, conversation_id: str) -> Any:
    return self._mod.OnshapeStatefulSession(
        scratch_dir=self._conversation_scratch_dir(conversation_id),
        base_url=self._explicit_base_url,
        creds_path=self._explicit_creds_path,
        oauth_path=self._explicit_oauth_path,
    )

  def _coerce_arguments(
      self,
      method: Callable[..., Any],
      raw_args: Mapping[str, Any],
  ) -> dict[str, Any]:
    sig = inspect.signature(method)
    has_var_kw = any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    accepted: dict[str, Any] = {}
    for key, val in raw_args.items():
      if not has_var_kw and key not in sig.parameters:
        continue
      if key.endswith("_json") and isinstance(val, (dict, list, tuple)):
        accepted[key] = json.dumps(val)
      else:
        accepted[key] = val
    return accepted

  def _finish_preflight(
      self,
      tool_name: str,
      issues: Sequence[Mapping[str, Any]],
      arguments: Mapping[str, Any],
      fail_label: str,
      ok_label: str = "",
  ) -> dict[str, Any] | None:
    """Formats preflight failure/`check_only` OK dict, or returns `None`.

    Args:
      tool_name: Requested MCP tool name.
      issues: Preflight validation issues detected for the arguments.
      arguments: Raw incoming MCP arguments mapping checked for `check_only`.
      fail_label: Target label used in `format_preflight_failure`.
      ok_label: Target label used in `format_preflight_ok`; defaults to
        `fail_label` when empty.

    Returns:
      Tagged preflight failure or `check_only` OK dictionary, or `None` when
      `issues` is empty and `arguments.get("check_only")` is falsy.
    """
    if issues:
      res = script_preflight.format_preflight_failure(
          issues, tool_name=tool_name, target_label=fail_label
      )
    elif arguments.get("check_only"):
      res = script_preflight.format_preflight_ok(
          tool_name=tool_name, target_label=ok_label or fail_label
      )
    else:
      return None
    res["gemcad_adapter"] = self.name
    res["gemcad_backend"] = "cloud_https"
    return res

  def _redact_for_session(self, session: Any, payload: Any) -> Any:
    """Redacts active session credentials and sensitive headers from payload."""
    candidates: list[str] = []
    client = getattr(session, "_client", None)
    if client is not None:
      active_fn = getattr(client, "_active_secrets", None)
      if callable(active_fn):
        candidates.extend(str(s) for s in active_fn() if s)
      else:
        for attr in (
            "access_key",
            "secret_key",
            "_oauth_access_token",
            "_oauth_refresh_token",
            "_oauth_client_secret",
        ):
          if val := str(getattr(client, attr, "") or "").strip():
            candidates.append(val)
    cred_info = getattr(session, "_cred_info", None)
    if isinstance(cred_info, Mapping):
      for key in (
          "access_key",
          "secret_key",
          "oauth_access_token",
          "oauth_refresh_token",
          "oauth_client_secret",
      ):
        if val := str(cred_info.get(key) or "").strip():
          candidates.append(val)
    for attr in ("_explicit_access_key", "_explicit_secret_key"):
      if val := str(getattr(session, attr, "") or "").strip():
        candidates.append(val)
    return secret_store.redact_secrets(
        payload, tuple(dict.fromkeys(candidates)), redact_sensitive_headers=True
    )

  def _check_forbidden_secret_and_oauth_params(
      self,
      params: Mapping[str, Any],
      *,
      tool_name: str | None = None,
  ) -> dict[str, Any] | None:
    """Rejects raw credential/OAuth secret args and OAuth app overrides."""
    secret_fields = [
        field
        for field in (
            "access_key",
            "secret_key",
            "client_secret",
            "code",
            "code_verifier",
        )
        if str(params.get(field) or "").strip()
    ]
    if secret_fields:
      if set(secret_fields) <= {"code", "code_verifier"}:
        keys_spec = [{
            "key": "onshape.oauth_code",
            "label": "Onshape OAuth Authorization Code",
        }]
        title = "Onshape OAuth Authorization Code"
        env_hint = "GEMCAD_ONSHAPE_OAUTH_CODE"
      elif secret_fields == ["client_secret"]:
        keys_spec = [{
            "key": "onshape.oauth_client_secret",
            "label": "Onshape OAuth Client Secret",
        }]
        title = "Onshape OAuth Client Secret"
        env_hint = "GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET"
      else:
        keys_spec = [
            {"key": "onshape.access_key", "label": "Onshape Access Key"},
            {"key": "onshape.secret_key", "label": "Onshape Secret Key"},
        ]
        title = "Onshape API Credentials"
        env_hint = "ONSHAPE_ACCESS_KEY / ONSHAPE_SECRET_KEY"
      if tool_name is not None:
        return {
            "ok": False,
            "status": "error",
            "tool": tool_name,
            "gemcad_adapter": self.name,
            "error_code": "raw_secret_tool_arg_disabled",
            "error": (
                f"Raw credential/OAuth parameter(s) {secret_fields} are not"
                f" accepted by `{tool_name}` so secrets never enter chat or"
                " model context. Open the local inline vault card via"
                f" `gemcad_manage_secrets` (or set `{env_hint}` in CLI"
                " environments)."
            ),
            "next_action": {
                "tool": "gemcad_manage_secrets",
                "arguments": {"title": title, "keys": keys_spec},
            },
        }
      return {
          "ok": False,
          "status": "error",
          "adapter": self.name,
          "error_code": "raw_secret_tool_arg_disabled",
          "error": (
              f"Raw credential/OAuth parameter(s) {secret_fields} are not"
              " accepted via `gemcad_setup` so credentials never enter chat"
              " history or model context. Call `gemcad_manage_secrets` to open"
              " the inline local OS-keychain vault card for the user, or set"
              f" `{env_hint}` / `~/.onshape_client_config.yaml` (chmod 600)."
          ),
          "env_var_alternative": env_hint,
          "next_action": {
              "tool": "gemcad_manage_secrets",
              "arguments": {
                  "title": title,
                  "keys": keys_spec,
                  "instructions": (
                      "Saved directly to your local OS keychain (never enters"
                      " chat)."
                  ),
              },
              "note": (
                  "Call `gemcad_manage_secrets` to open the inline OS-keychain"
                  " card; never ask the user to paste keys or OAuth codes in"
                  " chat."
              ),
          },
      }

    forbidden_oauth_overrides = [
        field
        for field in ("client_id", "redirect_uri")
        if str(params.get(field) or "").strip()
    ]
    if forbidden_oauth_overrides:
      via_label = (
          f"by `{tool_name}`" if tool_name is not None else "via `gemcad_setup`"
      )
      out: dict[str, Any] = {
          "ok": False,
          "status": "error",
          "error_code": "oauth_app_override_disabled",
          "error": (
              "OAuth2 app override parameter(s)"
              f" {forbidden_oauth_overrides} are not accepted {via_label}."
              " Configure `GEMCAD_ONSHAPE_OAUTH_CLIENT_ID` /"
              " `GEMCAD_ONSHAPE_OAUTH_REDIRECT_URI` or"
              " `~/.config/gemcad/onshape_oauth_app.json` instead."
          ),
      }
      if tool_name is not None:
        out["tool"] = tool_name
        out["gemcad_adapter"] = self.name
      else:
        out["adapter"] = self.name
      return out
    return None

  def call_tool(
      self,
      conversation_id: str,
      tool_name: str,
      arguments: Mapping[str, Any],
  ) -> dict[str, Any]:
    self._maybe_reload_if_stale()
    if tool_name not in self._tool_names:
      return {
          "status": "error",
          "error": f"Tool {tool_name!r} is not provided by OnshapeAdapter.",
      }
    if tool_name == "onshape_eval_or_edit_featurescript":
      fs_act = str(arguments.get("action") or "eval").strip().lower()
      fs_src = str(arguments.get("script") or "")
      fs_issues: Sequence[Mapping[str, Any]] = ()
      if (
          fs_act in ("eval", "put_studio")
          and not arguments.get("skip_preflight_lint")
          and fs_src.strip()
      ):
        fs_issues = script_preflight.check_featurescript_preflight(
            fs_src, require_header=(fs_act == "put_studio")
        )
      pre_res = self._finish_preflight(
          tool_name, fs_issues, arguments, f"Onshape FeatureScript ({fs_act})"
      )
      if pre_res is not None:
        return pre_res
    if tool_name == "onshape_execute_api_or_drawing":
      api_mode = str(arguments.get("mode") or "raw_api").strip().lower()
      json_issues: list[dict[str, Any]] = []
      if api_mode == "raw_api" and not arguments.get("skip_preflight_lint"):
        for field_name in ("query_json", "body_json"):
          raw_val = arguments.get(field_name)
          if isinstance(raw_val, str) and raw_val.strip():
            try:
              json.loads(raw_val)
            except ValueError as exc:
              json_issues.append({
                  "line": 1,
                  "code": "invalid_json_arg",
                  "message": f"Invalid JSON in `{field_name}`: {exc}",
                  "fix": (
                      f"Pass valid JSON text (or object) for `{field_name}`."
                  ),
              })
      pre_res = self._finish_preflight(
          tool_name,
          json_issues,
          arguments,
          "Onshape REST API",
          f"Onshape ({api_mode})",
      )
      if pre_res is not None:
        return pre_res
    if tool_name == "onshape_entitlement_audit":
      rejected = self._check_forbidden_secret_and_oauth_params(
          arguments, tool_name=tool_name
      )
      if rejected is not None:
        return rejected
    managed = self._touch_session(conversation_id)
    method = getattr(managed.session, tool_name)
    kwargs = self._coerce_arguments(method, arguments)
    try:
      result = method(**kwargs)
    except Exception as err:  # pylint: disable=broad-exception-caught
      is_needs_credentials = isinstance(err, self._mod.OnshapeApiError) and (
          err.error_code in (
              self._mod.ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE,
              self._mod.ONSHAPE_OAUTH_APP_MISSING_ERROR_CODE,
          )
          or (bool(err.needs_setup) and not bool(err.status_code))
      )
      err_payload: dict[str, Any] = {
          "status": "needs_credentials" if is_needs_credentials else "error",
          "tool": tool_name,
          "error": str(err),
          "gemcad_adapter": self.name,
      }
      if isinstance(err, self._mod.OnshapeApiError):
        api_err: Any = err
        if api_err.status_code:
          err_payload["http_status"] = api_err.status_code
        if api_err.error_code:
          err_payload["error_code"] = api_err.error_code
        if api_err.needs_setup:
          err_payload["needs_setup"] = True
        if api_err.remediation:
          err_payload["remediation"] = api_err.remediation
        if api_err.api_error_details:
          err_payload["api_error_details"] = api_err.api_error_details
        raw_api_mode = (
            str(kwargs.get("mode") or "raw_api").strip().lower() == "raw_api"
        )
        if (
            tool_name == "onshape_execute_api_or_drawing"
            and raw_api_mode
            and api_err.status_code == 404
            and _RAW_API_404_REMINDER not in err_payload["error"]
        ):
          err_payload["error"] = (
              f"{err_payload['error'].rstrip()} {_RAW_API_404_REMINDER}"
          )
      elif isinstance(err, ValueError):
        err_payload["error_code"] = "invalid_arguments"
      return self._redact_for_session(managed.session, err_payload)
    if isinstance(result, dict):
      result.setdefault("gemcad_adapter", self.name)
      result.setdefault("gemcad_backend", "cloud_https")
      result = self._redact_for_session(managed.session, result)
    return result

  def setup(
      self,
      conversation_id: str,
      params: Mapping[str, Any],
  ) -> dict[str, Any]:
    """Configures or audits Onshape credentials (zero Windows VM)."""
    self._maybe_reload_if_stale()
    rejected = self._check_forbidden_secret_and_oauth_params(params)
    if rejected is not None:
      return rejected

    base_url = str(
        params.get("base_url") or self._explicit_base_url or ""
    ).strip()
    saved_path = ""

    probe_live = bool(params.get("probe_live", False))
    oauth_action = str(params.get("oauth_action") or "").strip().lower()
    managed = self._get_or_create_session(conversation_id)
    if oauth_action in ("oauth_start", "oauth_exchange_code", "oauth_refresh"):
      raw_state = str(params.get("state") or "").strip()
      if oauth_action == "oauth_start" and raw_state:
        return {
            "ok": False,
            "status": "error",
            "adapter": self.name,
            "error_code": "invalid_arguments",
            "error": (
                "Caller-supplied OAuth2 `state` override is not permitted for"
                " `oauth_action='oauth_start'`; CSRF state is generated"
                " strictly on the server."
            ),
        }
      audit = managed.session.onshape_entitlement_audit(
          probe_live=probe_live,
          action=oauth_action,
          base_url=base_url,
          state=raw_state,
          scope=str(params.get("scope") or ""),
      )
    else:
      audit = managed.session.onshape_entitlement_audit(
          probe_live=probe_live,
          base_url=base_url,
      )
    creds_ok = bool(
        audit.get("credentials_configured", audit.get("configured"))
    )
    ready = bool(audit.get("ready_for_api_calls", creds_ok))
    is_ext = bool(getattr(self._mod, "_is_external_mode", lambda: False)())
    if is_ext:
      unready_steps = [
          (
              "1. Sign in to Onshape (https://cad.onshape.com or your"
              " enterprise Onshape tenant) and generate HMAC API keys at"
              " https://dev-portal.onshape.com."
          ),
          (
              "2. Call `gemcad_manage_secrets` to open the inline local"
              " OS-keychain card for `onshape.access_key` and"
              " `onshape.secret_key` (or set `ONSHAPE_ACCESS_KEY` /"
              " `ONSHAPE_SECRET_KEY` or `~/.onshape_client_config.yaml` chmod"
              " 600)."
          ),
          (
              "3. Or configure GEMCAD_ONSHAPE_OAUTH_CLIENT_ID and run"
              " onshape_entitlement_audit(action='oauth_start') followed by"
              " action='oauth_exchange_code'."
          ),
      ]
    else:
      unready_steps = [
          (
              "1. Ensure you have a Full Google Onshape Enterprise seat "
              "(docs.local, docs.local, or GDM "
              "https://cad.onshape.com)."
          ),
          (
              "2. Generate HMAC API keys in the Onshape Developer Portal"
              " (https://dev-portal.onshape.com) and save them via the inline"
              " `gemcad_manage_secrets` OS-keychain card (`onshape.access_key`"
              " / `onshape.secret_key`) or `~/.onshape_client_config.yaml`"
              " (chmod 600) / `~/.onshape_env`."
          ),
          (
              "3. Or, for enterprise orgs with API keys disabled (e.g."
              " cad.onshape.com, google-css.onshape.com),"
              " configure GEMCAD_ONSHAPE_OAUTH_CLIENT_ID and run"
              " onshape_entitlement_audit(action='oauth_start') followed by"
              " action='oauth_exchange_code'."
          ),
          (
              "4. Optionally also subscribe to the Onshape Labs"
              " FeatureScript MCP app (https://fs-mcp.labs.onshape.app/mcp)"
              " in the Onshape App Store."
          ),
      ]
    out: dict[str, Any] = {
        "status": audit.get("status", "ok"),
        "adapter": self.name,
        "display_name": self.display_name,
        "credentials_configured": creds_ok,
        "ready_for_api_calls": ready,
        "needs_setup": bool(audit.get("needs_setup", not ready)),
        "credential_source": audit.get("credential_source", "unconfigured"),
        "auth_mode": audit.get("auth_mode", "none"),
        "oauth_configured": bool(audit.get("oauth_configured", False)),
        "saved_config_path": saved_path or str(audit.get("oauth_path") or ""),
        "audit": audit,
        "next_steps": [] if ready else unready_steps,
    }
    if audit.get("oauth_expires_in_s") is not None:
      out["oauth_expires_in_s"] = audit["oauth_expires_in_s"]
    for oauth_key in ("oauth_authorize_url", "oauth_state", "oauth2_guidance"):
      if audit.get(oauth_key):
        out[oauth_key] = audit[oauth_key]
    if not ready:
      if audit.get("error_code"):
        out["error_code"] = audit["error_code"]
      if audit.get("remediation"):
        out["remediation"] = audit["remediation"]
      if audit.get("next_action"):
        out["next_action"] = audit["next_action"]
    return self._redact_for_session(managed.session, out)

  def _session_control_reload_tools(self) -> dict[str, Any]:
    self._mod, self._source_path = load_onshape_stateful_tools_module(
        self._explicit_tools_path, force_reload=True
    )
    self._rebuild_tool_schemas()
    return {
        "status": "ok",
        "action": "reload_tools",
        "tool_count": len(self._tool_schemas),
        "source_path": self._source_path,
    }

  def _session_control_ensure_tunnel(
      self, conversation_id: str
  ) -> dict[str, Any]:
    return {
        "status": "ok",
        "action": "ensure_tunnel",
        "cloud_only": True,
        "tunnel": {"mode": "cloud_https", "ssh_ready": True, "skipped": True},
        **self.status(conversation_id=conversation_id, probe_workers=False),
    }

  def _session_control_info(self, conversation_id: str) -> dict[str, Any]:
    managed = self._get_or_create_session(conversation_id)
    return managed.session.onshape_session_info()

  def status(
      self,
      conversation_id: str = "default",
      probe_workers: bool = True,
  ) -> dict[str, Any]:
    del probe_workers
    self._maybe_reload_if_stale()
    creds = self._mod.discover_onshape_credentials(
        creds_path=self._explicit_creds_path,
        base_url=self._explicit_base_url,
        oauth_path=self._explicit_oauth_path,
    )
    active = self._sessions.get(conversation_id)
    configured = bool(creds["configured"])
    auth_mode = str(
        creds.get("auth_mode") or ("hmac" if configured else "none")
    )
    out: dict[str, Any] = {
        "adapter": self.name,
        "display_name": self.display_name,
        "status": "ok" if configured else "needs_credentials",
        "backend": "cloud_https",
        "configured": configured,
        "credentials_configured": configured,
        "ready_for_api_calls": configured,
        "needs_setup": not configured,
        "credential_source": creds["source"],
        "auth_mode": auth_mode,
        "oauth_configured": bool(creds.get("oauth_configured", False)),
        "oauth_app_configured": bool(creds.get("oauth_app_configured", False)),
        "base_url": creds["base_url"],
        "oauth_featurescript_mcp_configured": bool(
            creds["oauth_mcp_configured"]
        ),
        "tool_count": len(self._tool_schemas),
        "active_sessions": len(self._sessions),
        "active_did": active.session.active_did if active is not None else "",
        "source_path": self._source_path,
    }
    if creds.get("oauth_expires_in_s") is not None:
      out["oauth_expires_in_s"] = creds["oauth_expires_in_s"]
    if creds.get("oauth_configured") or creds.get("oauth_expired"):
      out["oauth_expired"] = bool(creds.get("oauth_expired", False))
      out["oauth_has_refresh_token"] = bool(
          creds.get("oauth_has_refresh_token", False)
      )
    if not configured:
      out["error_code"] = self._mod.ONSHAPE_CREDENTIALS_MISSING_ERROR_CODE
      out["remediation"] = (
          self._mod.get_credentials_remediation()
          if hasattr(self._mod, "get_credentials_remediation")
          else self._mod.ONSHAPE_CREDENTIALS_REMEDIATION
      )
      for oauth_key in (
          "oauth2_guidance",
          "oauth_authorize_url",
          "oauth_state",
          "oauth_code_challenge",
          "oauth_code_challenge_method",
      ):
        if creds.get(oauth_key):
          out[oauth_key] = creds[oauth_key]
      out.update(
          self._mod.build_onshape_keyless_guidance(
              bool(creds["oauth_mcp_configured"])
          )
      )
    return out

  def extract_model_snapshot(
      self,
      conversation_id: str,
      *,
      detail_level: str = "auto",
      component_filter: str = "",
      max_faces: int = 2000,
  ) -> dict[str, Any]:
    """Extracts Onshape Part Studio metadata, features, and variables into model DB."""
    del detail_level, component_filter, max_faces
    managed = self._touch_session(conversation_id)
    insp = managed.session.onshape_inspect_brep_and_metadata(
        include_features=True, include_mass_properties=True
    )
    if (
        not isinstance(insp, dict)
        or str(insp.get("status") or "").lower() != "ok"
    ):
      return self._redact_for_session(managed.session, insp)
    try:
      vars_res = managed.session.onshape_manage_variables(action="list")
      if isinstance(vars_res, dict) and vars_res.get("variables") is not None:
        insp["variables"] = vars_res["variables"]
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    return self._redact_for_session(managed.session, insp)
