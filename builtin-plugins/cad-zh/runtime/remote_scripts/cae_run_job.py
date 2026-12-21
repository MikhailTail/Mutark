"""Windows CAE solver dispatch script (Uplink v2 Python fast path).

Executes real commercial CAE / ID solver discovery, optional <1.5s FlexLM TCP
license reachability preflight, BOM-free input/deck staging, argument assembly,
and detached or synchronous solver execution without PowerShell
`-EncodedCommand`
size or ConstrainedLanguage constraints.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent import futures
import fnmatch
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from typing import Any
import urllib.parse

_UNSAFE_CMD_META_RE = re.compile(r"[&|<>^%!\r\n]")
_SAFE_JOB_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_RHINO_RUNSCRIPT_RE = re.compile(
    r'^/runscript=_-RunPythonScript "[^"&|<>^%!\r\n]+" _Exit$'
)
_PORT_AT_HOST_RE = re.compile(r"^(\d*)@([^@:\s]+)$")
_HOST_PORT_RE = re.compile(r"^(?:\[([0-9A-Fa-f:]+)\]|([^\s@:/\\]+)):(\d{1,5})$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")
_FLEXLM_SERVER_LINE_RE = re.compile(
    r"^\s*SERVER\s+(\S+)\s+\S+(?:\s+(\d+))?", re.IGNORECASE
)
_RLM_HOST_LINE_RE = re.compile(
    r"^\s*HOST\s+(\S+)\s+\S+(?:\s+(\d+))?", re.IGNORECASE
)


def _discover_solver_exe(discovery: Mapping[str, Any]) -> str:
  """Resolves the highest-version matching solver executable on Windows."""
  env_glob = str(discovery.get("env_glob") or "").strip()
  env_rels = [str(r) for r in discovery.get("env_rels") or () if str(r)]
  path_pats = [str(p) for p in discovery.get("path_pats") or () if str(p)]
  cmd_names = [str(c) for c in discovery.get("cmd_names") or () if str(c)]

  if env_glob:
    pattern = env_glob[4:] if env_glob.lower().startswith("env:") else env_glob
    env_matches = [
        (k, v)
        for k, v in os.environ.items()
        if v and fnmatch.fnmatchcase(k.upper(), pattern.upper())
    ]
    env_matches.sort(key=lambda item: item[0].upper(), reverse=True)
    for _, root_dir in env_matches:
      for rel in env_rels:
        joined = os.path.join(root_dir, rel)
        hits = sorted(glob.glob(joined), reverse=True)
        for hit in hits:
          if os.path.isfile(hit):
            return hit

  for pat in path_pats:
    hits = sorted(glob.glob(pat), reverse=True)
    for hit in hits:
      if os.path.isfile(hit):
        return hit

  for cname in cmd_names:
    found = shutil.which(cname)
    if found:
      return found
  return ""


def _probe_tcp(host: str, port: int, timeout_s: float) -> bool:
  """Probes TCP reachability for a single FlexLM license endpoint."""
  try:
    with socket.create_connection(
        (host, int(port)), timeout=max(0.1, float(timeout_s))
    ):
      return True
  except OSError:
    return False


def _parse_lic_file_servers_fallback(
    path: str, *, default_port: int = 27000
) -> tuple[list[tuple[str, int]], bool]:
  """Parses FlexLM `SERVER` / RLM `HOST` lines from a local `.lic`/`.dat` file."""
  if path.lower().endswith(".alf"):
    return [], os.path.isfile(path)
  try:
    with open(path, "rb") as fh:
      raw = fh.read(512 * 1024)
  except OSError:
    return [], False
  text = raw.decode("utf-8-sig", errors="replace")
  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()
  has_directive = False
  saw_this_host = False
  for raw_line in text.splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    flex_m = _FLEXLM_SERVER_LINE_RE.match(line)
    if flex_m:
      host = flex_m.group(1).strip()
      port = int(flex_m.group(2)) if flex_m.group(2) else int(default_port)
      if host.lower() == "this_host":
        saw_this_host = True
        continue
      if host and 1 <= port <= 65535 and (host.lower(), port) not in seen:
        seen.add((host.lower(), port))
        endpoints.append((host, port))
      continue
    rlm_m = _RLM_HOST_LINE_RE.match(line)
    if rlm_m:
      host = rlm_m.group(1).strip()
      port = int(rlm_m.group(2)) if rlm_m.group(2) else 5053
      if host.lower() == "this_host":
        saw_this_host = True
        continue
      if host and 1 <= port <= 65535 and (host.lower(), port) not in seen:
        seen.add((host.lower(), port))
        endpoints.append((host, port))
      continue
    has_directive = True
  if saw_this_host:
    return endpoints, True
  if endpoints:
    return endpoints, False
  return [], has_directive


def _run_license_preflight(
    lic_cfg: Mapping[str, Any],
) -> tuple[bool, list[str]]:
  """Runs <1.5s parallel TCP FlexLM reachability pre-check.

  Uses the injected `license_preflight` preamble (`check_license_preflight` +
  `LicensePreflightSpec`) when rendered via `script_loader`, and falls back to
  an equivalent standalone `.lic`-aware parser + parallel TCP prober when
  imported directly in unit tests.

  Args:
    lic_cfg: License preflight config containing `suite`, `env_vars`,
      `default_port`, `default_endpoints`,
      `allow_default_endpoints_when_unconfigured`, and `timeout_s`.

  Returns:
    Tuple `(all_unreachable, checked_endpoints)` where `all_unreachable` is True
    only when TCP network endpoints were configured/discovered (and no
    nodelocked license file was found) and none responded within `timeout_s`.
  """
  if not lic_cfg:
    return False, []
  suite = str(lic_cfg.get("suite") or "cae").strip() or "cae"
  env_vars = tuple(str(v) for v in lic_cfg.get("env_vars") or () if str(v))
  try:
    default_port = int(lic_cfg.get("default_port") or 27000)
  except (TypeError, ValueError):
    default_port = 27000
  allow_defaults = bool(
      lic_cfg.get("allow_default_endpoints_when_unconfigured", True)
  )
  raw_defaults = lic_cfg.get("default_endpoints") or ()
  default_endpoints: list[tuple[str, int]] = []
  for item in raw_defaults:
    if isinstance(item, (list, tuple)) and len(item) == 2:
      try:
        host_s = str(item[0]).strip()
        port_i = int(item[1])
      except (TypeError, ValueError):
        continue
      if host_s and 1 <= port_i <= 65535:
        default_endpoints.append((host_s, port_i))
  timeout_s = max(0.25, min(5.0, float(lic_cfg.get("timeout_s") or 1.5)))

  spec_cls = globals().get("LicensePreflightSpec")
  check_fn = globals().get("check_license_preflight")
  if callable(spec_cls) and callable(check_fn):
    spec = spec_cls(
        suite=suite,
        env_vars=env_vars,
        default_port=default_port,
        default_endpoints=tuple(default_endpoints),
        allow_default_endpoints_when_unconfigured=allow_defaults,
        timeout_s=timeout_s,
    )
    res = check_fn(
        spec,
        is_windows=(os.name == "nt"),
        allow_in_tests=True,
        probe_fn=_probe_tcp,
    )
    if isinstance(res, Mapping) and not res.get("ok", True):
      checked = [
          str(ep)
          for ep in (
              res.get("checked_endpoints")
              or res.get("license_endpoints_checked")
              or ()
          )
      ]
      return True, checked
    return False, []

  # Standalone fallback when `cae_run_job.py` is executed without preamble.
  lic_skip = False
  endpoints: list[tuple[str, int]] = []
  seen: set[tuple[str, int]] = set()

  def _add_ep(host_s: str, port_i: int) -> None:
    clean_h = host_s.strip()
    if not clean_h or not (1 <= int(port_i) <= 65535):
      return
    key = (clean_h.lower(), int(port_i))
    if key not in seen:
      seen.add(key)
      endpoints.append((clean_h, int(port_i)))

  for ev in env_vars:
    raw_val = os.environ.get(ev, "").strip()
    if not raw_val:
      continue
    for tok in re.split(r"[,;\r\n]+", raw_val):
      part = tok.strip().strip("\"'")
      if not part:
        continue
      if part.lower().startswith(("http://", "https://")):
        try:
          parsed_url = urllib.parse.urlsplit(part)
          if parsed_url.hostname:
            url_port = parsed_url.port or (
                443 if parsed_url.scheme.lower() == "https" else 80
            )
            _add_ep(parsed_url.hostname, url_port)
            continue
        except ValueError:
          pass
      match = _PORT_AT_HOST_RE.match(part)
      if match:
        port_val = int(match.group(1)) if match.group(1) else default_port
        _add_ep(match.group(2), port_val)
        continue
      if not _WIN_DRIVE_RE.match(part):
        hp_m = _HOST_PORT_RE.match(part)
        if hp_m:
          _add_ep(hp_m.group(1) or hp_m.group(2) or "", int(hp_m.group(3)))
          continue
      cand = os.path.expanduser(part)
      if os.path.isfile(cand):
        file_eps, nodelocked = _parse_lic_file_servers_fallback(
            cand, default_port=default_port
        )
        for fh_s, fp_i in file_eps:
          _add_ep(fh_s, fp_i)
        if nodelocked:
          lic_skip = True
      elif _WIN_DRIVE_RE.match(part) or part.lower().endswith(
          (".lic", ".dat", ".alf")
      ):
        lic_skip = True

  if not lic_skip and not endpoints and allow_defaults:
    for h_s, p_i in default_endpoints:
      _add_ep(h_s, p_i)

  if lic_skip or not endpoints:
    return False, []

  checked = [f"{h}:{p}" for h, p in endpoints]
  any_ok = False
  with futures.ThreadPoolExecutor(max_workers=min(8, len(endpoints))) as pool:
    futs = [pool.submit(_probe_tcp, h, p, timeout_s) for h, p in endpoints]
    for fut in futs:
      try:
        if fut.result():
          any_ok = True
      except Exception:  # pylint: disable=broad-exception-caught
        continue
  return (not any_ok), checked


def _validate_solver_args(args: Sequence[str]) -> None:
  """Rejects unsafe cmd.exe metacharacters and malformed quotes in arguments."""
  for raw_tok in args:
    tok = str(raw_tok)
    if _UNSAFE_CMD_META_RE.search(tok):
      raise ValueError("Unsafe cmd.exe metacharacter in solver argument.")
    if '"' in tok and not _RHINO_RUNSCRIPT_RE.match(tok):
      raise ValueError("Unsafe double quote in solver argument.")
    if any(ch.isspace() for ch in tok) and tok.endswith("\\"):
      raise ValueError("Unsafe trailing backslash in quoted solver argument.")


def _tail_file(path: str, max_lines: int) -> str:
  """Reads up to the last `max_lines` lines from `path`, returning '' if missing."""
  if not path or not os.path.isfile(path):
    return ""
  try:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
      return "\n".join(fh.read().splitlines()[-max_lines:])
  except OSError:
    return ""


def _resolve_floefd_xmlconfig(input_path: str) -> str:
  """Resolves Simcenter FloEFD `.xmlconfig` path matching `cae_floefd_args.ps1`."""
  if os.path.isdir(input_path):
    cands: list[tuple[int, str]] = []
    for root, _, files in os.walk(input_path):
      for fname in files:
        if fname.lower().endswith(".xmlconfig"):
          full = os.path.join(root, fname)
          depth = full.replace("/", "\\").count("\\")
          cands.append((depth, full))
    if cands:
      cands.sort(key=lambda item: (item[0], item[1].lower()))
      return cands[0][1]
    return ""
  if input_path.lower().endswith(".xmlconfig"):
    return input_path
  if input_path.lower().endswith(".fld"):
    parent_dir = os.path.dirname(input_path)
    if parent_dir and os.path.isdir(parent_dir):
      cands_fld = sorted(
          os.path.join(parent_dir, fn)
          for fn in os.listdir(parent_dir)
          if fn.lower().endswith(".xmlconfig")
          and os.path.isfile(os.path.join(parent_dir, fn))
      )
      if cands_fld:
        return cands_fld[0]
    return ""
  return input_path


def _build_args_from_spec(
    args_spec: Mapping[str, Any],
    *,
    run_dir: str,
    input_path: str,
    deck_path: str,
    out_path: str,
) -> tuple[list[str], str, str, dict[str, str], bool]:
  """Builds solver CLI args, work_dir, out_path, and extra env from `args_spec`.

  Args:
    args_spec: Declarative solver argument specification dictionary.
    run_dir: Job scratch directory path on the Windows host.
    input_path: Resolved input file or directory path on Windows.
    deck_path: Staged inline deck/script path (or `input_path` when absent).
    out_path: Default solver output log path inside `run_dir`.

  Returns:
    Tuple `(arg_list, work_dir, out_path, extra_env, floefd_xmlconfig_missing)`.
  """
  mode = str(args_spec.get("mode") or "template").strip().lower()
  work_dir = run_dir
  extra_env: dict[str, str] = {}
  extra_tokens = [str(t) for t in args_spec.get("extra_tokens") or ()]

  if mode == "template":
    subst = {
        "$runDir": run_dir,
        "$inputPath": input_path,
        "$deckPath": deck_path,
        "$outPath": out_path,
    }
    raw_args = [str(a) for a in args_spec.get("args") or ()]
    arg_list = [subst.get(tok, tok) for tok in raw_args]
    return arg_list, work_dir, out_path, extra_env, False

  if mode == "abaqus":
    safe_job = str(args_spec.get("job_name") or "gemcad_job")
    cores = max(1, int(args_spec.get("cpus") or 1))
    arg_list = [
        f"job={safe_job}",
        f"input={input_path}",
        f"cpus={cores}",
        "interactive",
        *extra_tokens,
    ]
    return arg_list, work_dir, out_path, extra_env, False

  if mode == "floefd":
    xml_path = _resolve_floefd_xmlconfig(input_path)
    if not xml_path:
      return [], work_dir, out_path, extra_env, True
    if _UNSAFE_CMD_META_RE.search(xml_path) or '"' in xml_path:
      raise ValueError(
          "Unsafe cmd.exe metacharacters in resolved FloEFD xmlconfig path."
      )
    xml_parent = os.path.dirname(xml_path)
    if xml_parent and os.path.isdir(xml_parent):
      work_dir = xml_parent
    is_continue = bool(args_spec.get("is_continue", False))
    cores = max(1, int(args_spec.get("cpus") or 1))
    mode_args = ["/s", "/continue"] if is_continue else ["/m", "/s"]
    arg_list = [
        *mode_args,
        f"/processors:{cores}",
        f"/config:{xml_path}",
        *extra_tokens,
    ]
    return arg_list, work_dir, out_path, extra_env, False

  if mode == "comsol":
    win_out = str(args_spec.get("output_file") or "").strip()
    eff_out = win_out or os.path.join(run_dir, "gemcad_comsol_solved.mph")
    arg_list = [
        "batch",
        "-inputfile",
        input_path,
        "-outputfile",
        eff_out,
        *extra_tokens,
    ]
    return arg_list, work_dir, eff_out, extra_env, False

  if mode == "matlab":
    has_inline = bool(args_spec.get("has_inline_script", False))
    if has_inline:
      batch_target = "gemcad_batch_script"
    else:
      escaped_in = input_path.replace("'", "''")
      runner_path = os.path.join(run_dir, "gemcad_batch_runner.m")
      with open(runner_path, "w", encoding="utf-8", newline="\r\n") as fh:
        fh.write(f"run('{escaped_in}');\n")
      batch_target = "gemcad_batch_runner"
    arg_list = [
        "-sd",
        run_dir,
        "-batch",
        batch_target,
        "-logfile",
        out_path,
        *extra_tokens,
    ]
    return arg_list, work_dir, out_path, extra_env, False

  if mode == "rhino":
    arg_list = [
        "/nosplash",
        f'/runscript=_-RunPythonScript "{deck_path}" _Exit',
    ]
    if input_path:
      arg_list.append(input_path)
    return arg_list, work_dir, out_path, extra_env, False

  if mode == "keyshot":
    if bool(args_spec.get("set_ks_env", False)):
      win_out = str(args_spec.get("output_file") or "").strip()
      extra_env["GEMCAD_KS_INPUT"] = input_path
      extra_env["GEMCAD_KS_OUTPUT"] = win_out or os.path.join(
          run_dir, "gemcad_keyshot_render.png"
      )
    arg_list = ["-script", deck_path]
    return arg_list, work_dir, out_path, extra_env, False

  raise ValueError(f"Unsupported CAE args_spec mode: {mode!r}")


def _quote_cmd_arg(arg: str) -> str:
  """Quotes a single argument for a Windows `cmd.exe` batch invocation."""
  if any(ch.isspace() for ch in arg) or '"' in arg:
    return '"' + arg.replace('"', '""') + '"'
  return arg


def _validate_batch_path(path: str, label: str) -> None:
  """Rejects unsafe cmd.exe metacharacters, quotes, or newlines in paths."""
  val = str(path)
  if _UNSAFE_CMD_META_RE.search(val):
    raise ValueError(f"Unsafe cmd.exe metacharacter in {label}.")
  if '"' in val:
    raise ValueError(f"Unsafe double quote in {label}.")
  if any(ch.isspace() for ch in val) and val.endswith("\\"):
    raise ValueError(f"Unsafe trailing backslash in {label}.")


def _write_launch_cmd_file(
    launch_cmd_file: str,
    *,
    work_dir: str,
    exe: str,
    arg_list: Sequence[str],
    stdout_log: str,
    stderr_log: str,
    exit_code_file: str,
) -> None:
  """Writes a `gemcad_launch.cmd` batch wrapper matching `cae_poll_job.py`."""
  for path_val, label in (
      (launch_cmd_file, "launch_cmd_file"),
      (work_dir, "work_dir"),
      (exe, "exe"),
      (stdout_log, "stdout_log"),
      (stderr_log, "stderr_log"),
      (exit_code_file, "exit_code_file"),
  ):
    _validate_batch_path(path_val, label)
  _validate_solver_args(arg_list)
  quoted_args = " ".join(_quote_cmd_arg(a) for a in arg_list)
  is_bat = exe.lower().endswith((".bat", ".cmd"))
  invoke_prefix = f'call "{exe}"' if is_bat else f'"{exe}"'
  cmd_invoke = f"{invoke_prefix} {quoted_args}".rstrip()
  body = (
      "@echo off\r\n"
      f'cd /d "{work_dir}"\r\n'
      f'{cmd_invoke} > "{stdout_log}" 2> "{stderr_log}"\r\n'
      f'echo %ERRORLEVEL%> "{exit_code_file}"\r\n'
  )
  with open(launch_cmd_file, "wb") as fh:
    fh.write(body.encode("ascii", errors="replace"))


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
  """Terminates `proc` and its Windows child process tree cleanly."""
  pid = int(getattr(proc, "pid", 0) or 0)
  taskkill_ok = False
  if os.name == "nt" and pid > 0:
    try:
      tk = subprocess.run(
          ["taskkill", "/PID", str(pid), "/T", "/F"],
          check=False,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          timeout=10.0,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
      )
      taskkill_ok = tk.returncode == 0
    except (OSError, subprocess.SubprocessError):
      taskkill_ok = False
  if not taskkill_ok:
    try:
      proc.kill()
    except OSError:
      pass
  try:
    proc.wait(timeout=5.0)
  except (OSError, subprocess.SubprocessError):
    pass


def _spawn_detached_solver(
    *,
    exe: str,
    arg_list: Sequence[str],
    work_dir: str,
    stdout_log: str,
    stderr_log: str,
    launch_cmd_file: str,
    exit_code_file: str,
    child_env: Mapping[str, str],
) -> tuple[subprocess.Popen[Any], str]:
  """Spawns solver detached from Uplink stdout/stderr pipes."""
  if os.name == "nt":
    _write_launch_cmd_file(
        launch_cmd_file,
        work_dir=work_dir,
        exe=exe,
        arg_list=arg_list,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        exit_code_file=exit_code_file,
    )
    c_grp = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    c_det = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
    c_brk = getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000)
    cmd = ["cmd.exe", "/d", "/c", launch_cmd_file]
    try:
      proc = subprocess.Popen(
          cmd,
          cwd=work_dir,
          env=dict(child_env),
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          close_fds=True,
          creationflags=c_grp | c_det | c_brk,
      )
      return proc, "python_breakaway_popen"
    except OSError:
      proc = subprocess.Popen(
          cmd,
          cwd=work_dir,
          env=dict(child_env),
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          close_fds=True,
          creationflags=c_grp | c_det,
      )
      return proc, "python_detached_popen"

  # POSIX fallback used for local unit tests of `cae_run_job.main()`.
  sh_path = os.path.join(work_dir, "gemcad_launch.sh")
  with open(sh_path, "w", encoding="utf-8") as fh:
    fh.write("#!/bin/sh\n")
    fh.write('"$@" > "$GEMCAD_OUT_LOG" 2> "$GEMCAD_ERR_LOG"\n')
    fh.write("ec=$?\n")
    fh.write('printf "%s\\n" "$ec" > "$GEMCAD_EC_FILE"\n')
    fh.write("exit $ec\n")
  os.chmod(sh_path, 0o700)
  posix_env = dict(child_env)
  posix_env["GEMCAD_OUT_LOG"] = stdout_log
  posix_env["GEMCAD_ERR_LOG"] = stderr_log
  posix_env["GEMCAD_EC_FILE"] = exit_code_file
  proc = subprocess.Popen(
      [sh_path, exe, *arg_list],
      cwd=work_dir,
      env=posix_env,
      stdin=subprocess.DEVNULL,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      close_fds=True,
      start_new_session=True,
  )
  return proc, "posix_detached_popen"


def _collect_post_run_extras(
    solver_key: str,
    *,
    work_dir: str,
    out_path: str,
    returncode: int,
    solve_start_epoch: float,
) -> dict[str, str]:
  """Collects solver-specific post-run artifacts (FloEFD info.json / Abaqus dat)."""
  extras: dict[str, str] = {}
  if solver_key == "simcenter_floefd":
    info_json_path = ""
    info_json_text = ""
    if returncode == 0 and os.path.isdir(work_dir):
      cands: list[tuple[float, str]] = []
      for p in glob.glob(
          os.path.join(work_dir, "**", "*.info.json"), recursive=True
      ):
        try:
          mt = os.path.getmtime(p)
          if mt >= (solve_start_epoch - 2.0):
            cands.append((mt, p))
        except OSError:
          continue
      if cands:
        cands.sort(reverse=True)
        info_json_path = cands[0][1]
        try:
          with open(
              info_json_path, "r", encoding="utf-8", errors="replace"
          ) as f:
            info_json_text = f.read()
        except OSError:
          pass
    extras["info_json_path"] = info_json_path
    extras["info_json_text"] = info_json_text
  elif solver_key == "simulia_abaqus":
    dat_path = os.path.splitext(out_path)[0] + ".dat" if out_path else ""
    extras["dat_text"] = _tail_file(dat_path, 400)
  return extras


def _list_workdir_files(work_dir: str) -> list[str]:
  """Returns sorted regular file paths inside `work_dir`."""
  if not work_dir or not os.path.isdir(work_dir):
    return []
  try:
    return sorted(
        os.path.join(work_dir, fn)
        for fn in os.listdir(work_dir)
        if os.path.isfile(os.path.join(work_dir, fn))
    )
  except OSError:
    return []


def _read_exit_code_file(path: str, fallback: int = 0) -> int:
  """Parses integer exit code from `gemcad_exitcode.txt` if present."""
  if not path or not os.path.isfile(path):
    return fallback
  try:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
      raw = fh.read().strip()
    if raw and re.fullmatch(r"-?\d+", raw):
      return int(raw)
  except OSError:
    pass
  return fallback


def main(cfg: dict[str, Any]) -> None:
  """Dispatches a Windows CAE solver job and emits structured JSON stdout."""
  marker = str(cfg.get("marker") or "")
  solver_key = str(cfg.get("solver_key") or "")
  raw_job_id = str(cfg.get("job_id") or "").strip()
  job_id = (
      _SAFE_JOB_ID_RE.sub("_", raw_job_id).strip("_")
      or f"cae_{int(time.time() * 1000)}"
  )
  discovery = cfg.get("discovery")
  discovery_map = discovery if isinstance(discovery, Mapping) else {}

  exe = _discover_solver_exe(discovery_map)
  if not exe:
    print(marker + json.dumps({"found": False, "error": "solver_not_found"}))
    return

  lic_cfg = cfg.get("license_preflight")
  if isinstance(lic_cfg, Mapping) and lic_cfg:
    lic_unreachable, checked_eps = _run_license_preflight(lic_cfg)
    if lic_unreachable:
      print(
          marker + json.dumps({
              "found": True,
              "license_unreachable": True,
              "solver_exe": exe,
              "license_endpoints_checked": checked_eps,
          })
      )
      return

  run_dir_override = str(cfg.get("run_dir_override") or "").strip()
  if run_dir_override:
    run_dir = run_dir_override
  else:
    base_tmp = (
        os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    )
    run_dir = os.path.join(base_tmp, "gemcad_cae_jobs", job_id)
  os.makedirs(run_dir, exist_ok=True)

  win_input_path = str(cfg.get("win_input_path") or "").strip()
  staged_filename = str(cfg.get("staged_filename") or "").strip()
  staged_text = str(cfg.get("staged_text") or "")
  inline_deck_filename = str(cfg.get("inline_deck_filename") or "").strip()
  inline_deck_text = str(cfg.get("inline_deck_text") or "")

  input_path = win_input_path
  if win_input_path:
    if not os.path.exists(win_input_path):
      print(
          marker + json.dumps({
              "found": True,
              "input_missing": True,
              "solver_exe": exe,
              "input_path": win_input_path,
          })
      )
      return
  elif staged_filename:
    input_path = os.path.join(run_dir, os.path.basename(staged_filename))
    with open(input_path, "w", encoding="utf-8", newline="") as fh:
      fh.write(staged_text.lstrip("\ufeff"))

  if inline_deck_filename and inline_deck_text:
    deck_path = os.path.join(run_dir, os.path.basename(inline_deck_filename))
    with open(deck_path, "w", encoding="utf-8", newline="") as fh:
      fh.write(inline_deck_text.lstrip("\ufeff"))
  else:
    deck_path = input_path

  out_log_name = (
      str(cfg.get("output_log_filename") or "").strip() or "solver_output.log"
  )
  out_path = os.path.join(run_dir, os.path.basename(out_log_name))
  stdout_log = os.path.join(run_dir, "gemcad_stdout.log")
  stderr_log = os.path.join(run_dir, "gemcad_stderr.log")

  raw_args_spec = cfg.get("args_spec")
  args_spec = raw_args_spec if isinstance(raw_args_spec, Mapping) else {}
  arg_list, work_dir, out_path, extra_env, floefd_missing = (
      _build_args_from_spec(
          args_spec,
          run_dir=run_dir,
          input_path=input_path,
          deck_path=deck_path,
          out_path=out_path,
      )
  )
  if floefd_missing:
    print(
        marker + json.dumps({
            "found": True,
            "floefd_xmlconfig_missing": True,
            "solver_exe": exe,
            "input_path": input_path,
        })
    )
    return

  use_cmd_wrapper = bool(cfg.get("use_cmd_wrapper_for_bat", False))
  async_mode = bool(cfg.get("async_mode", False))
  auto_promote_sync = bool(cfg.get("auto_promote_sync", False))
  win_sync_wait_s = float(cfg.get("win_sync_wait_s") or 35.0)
  timeout_s = max(5.0, float(cfg.get("timeout_s") or 600.0))

  if (
      async_mode
      or auto_promote_sync
      or (use_cmd_wrapper and exe.lower().endswith((".bat", ".cmd")))
  ):
    _validate_solver_args(arg_list)

  child_env = dict(os.environ)
  child_env.update(extra_env)

  display_cmd = [exe, *arg_list]
  needs_bat_wrapper = use_cmd_wrapper and exe.lower().endswith((".bat", ".cmd"))
  if needs_bat_wrapper:
    _validate_batch_path(exe, "exe")
    _validate_solver_args(arg_list)

  solve_start_epoch = time.time()
  if async_mode or auto_promote_sync:
    launch_cmd_file = os.path.join(work_dir, "gemcad_launch.cmd")
    exit_code_file = os.path.join(work_dir, "gemcad_exitcode.txt")
    proc, detach_method = _spawn_detached_solver(
        exe=exe,
        arg_list=arg_list,
        work_dir=work_dir,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        launch_cmd_file=launch_cmd_file,
        exit_code_file=exit_code_file,
        child_env=child_env,
    )
    launch_pid = int(proc.pid)
    if async_mode:
      print(
          marker + json.dumps({
              "found": True,
              "async_started": True,
              "pid": launch_pid,
              "detach_method": detach_method,
              "solver_exe": exe,
              "run_dir": work_dir,
              "output_log": out_path,
              "stdout_log": stdout_log,
              "stderr_log": stderr_log,
              "command": display_cmd,
          })
      )
      return

    deadline = time.monotonic() + max(0.5, win_sync_wait_s)
    exited = False
    while time.monotonic() < deadline:
      if os.path.isfile(exit_code_file) or proc.poll() is not None:
        exited = True
        break
      time.sleep(0.25)

    log_text = _tail_file(out_path, 250)
    stdout_tail = _tail_file(stdout_log, 150)
    stderr_tail = _tail_file(stderr_log, 80)

    if not exited:
      print(
          marker + json.dumps({
              "found": True,
              "async_started": True,
              "auto_promoted_async": True,
              "pid": launch_pid,
              "detach_method": detach_method,
              "solver_exe": exe,
              "run_dir": work_dir,
              "output_log": out_path,
              "stdout_log": stdout_log,
              "stderr_log": stderr_log,
              "log_text": log_text,
              "stdout_tail": stdout_tail,
              "stderr_tail": stderr_tail,
              "command": display_cmd,
          })
      )
      return

    time.sleep(0.15)
    fallback_rc = int(proc.returncode) if proc.returncode is not None else 0
    rc = _read_exit_code_file(exit_code_file, fallback=fallback_rc)
    log_text = _tail_file(out_path, 250)
    stdout_tail = _tail_file(stdout_log, 150)
    stderr_tail = _tail_file(stderr_log, 80)
    payload: dict[str, Any] = {
        "found": True,
        "returncode": rc,
        "pid": launch_pid,
        "solver_exe": exe,
        "run_dir": work_dir,
        "output_log": out_path,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "log_text": log_text,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "artifacts": _list_workdir_files(work_dir),
        "command": display_cmd,
    }
    payload.update(
        _collect_post_run_extras(
            solver_key,
            work_dir=work_dir,
            out_path=out_path,
            returncode=rc,
            solve_start_epoch=solve_start_epoch,
        )
    )
    print(marker + json.dumps(payload))
    return

  creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
  timed_out = False
  if needs_bat_wrapper and os.name == "nt":
    # Execute `.bat`/`.cmd` via a validated batch wrapper so `subprocess`'s
    # `list2cmdline` never backslash-escapes inner double quotes for `cmd.exe`.
    sync_launch_cmd = os.path.join(work_dir, "gemcad_launch.cmd")
    sync_exit_code = os.path.join(work_dir, "gemcad_exitcode.txt")
    _write_launch_cmd_file(
        sync_launch_cmd,
        work_dir=work_dir,
        exe=exe,
        arg_list=arg_list,
        stdout_log=stdout_log,
        stderr_log=stderr_log,
        exit_code_file=sync_exit_code,
    )
    proc_sync = subprocess.Popen(
        ["cmd.exe", "/d", "/c", sync_launch_cmd],
        cwd=work_dir,
        env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )
    sync_pid = int(proc_sync.pid)
    try:
      proc_rc = int(proc_sync.wait(timeout=timeout_s))
    except subprocess.TimeoutExpired:
      _terminate_process_tree(proc_sync)
      timed_out = True
      proc_rc = -1
    rc = (
        -1
        if timed_out
        else _read_exit_code_file(sync_exit_code, fallback=proc_rc)
    )
  else:
    with open(stdout_log, "wb") as out_fh, open(stderr_log, "wb") as err_fh:
      proc_sync = subprocess.Popen(
          display_cmd,
          cwd=work_dir,
          env=child_env,
          stdin=subprocess.DEVNULL,
          stdout=out_fh,
          stderr=err_fh,
          creationflags=creationflags,
      )
      sync_pid = int(proc_sync.pid)
      try:
        rc = int(proc_sync.wait(timeout=timeout_s))
      except subprocess.TimeoutExpired:
        _terminate_process_tree(proc_sync)
        timed_out = True
        rc = -1

  log_text = _tail_file(out_path, 250)
  stdout_tail = _tail_file(stdout_log, 150)
  stderr_tail = _tail_file(stderr_log, 80)
  if timed_out:
    timeout_payload: dict[str, Any] = {
        "found": True,
        "status": "error",
        "ok": False,
        "timed_out": True,
        "error_code": "windows_command_timeout",
        "timeout_s": timeout_s,
        "returncode": rc,
        "pid": sync_pid,
        "solver_exe": exe,
        "run_dir": work_dir,
        "output_log": out_path,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "log_text": log_text,
        "stdout_tail": stdout_tail,
        "stderr_tail": stderr_tail,
        "artifacts": _list_workdir_files(work_dir),
        "command": display_cmd,
        "error": (
            f"Windows CAE solver `{solver_key}` timed out after"
            f" {timeout_s:.1f}s; terminated PID {sync_pid} process tree."
        ),
    }
    print(marker + json.dumps(timeout_payload))
    return
  sync_payload: dict[str, Any] = {
      "found": True,
      "returncode": rc,
      "pid": sync_pid,
      "solver_exe": exe,
      "run_dir": work_dir,
      "output_log": out_path,
      "stdout_log": stdout_log,
      "stderr_log": stderr_log,
      "log_text": log_text,
      "stdout_tail": stdout_tail,
      "stderr_tail": stderr_tail,
      "artifacts": _list_workdir_files(work_dir),
      "command": display_cmd,
  }
  sync_payload.update(
      _collect_post_run_extras(
          solver_key,
          work_dir=work_dir,
          out_path=out_path,
          returncode=rc,
          solve_start_epoch=solve_start_epoch,
      )
  )
  print(marker + json.dumps(sync_payload))
