"""External-first 3-layer connectivity transport backends for GemCAD.

Layer architecture:
  - Layer 1a (`LocalWindowsTransport`): DEFAULT on `os.name == "nt"` for BOTH
    external AND internal Windows hosts (including Antigravity Remote Control).
    Talks directly to `127.0.0.1:<port>` loopback worker daemons with owner-only
    token auth — zero SSH, zero corporate cert helpers, zero corporate
    dependencies.
  - Layer 1b (`StandardSshTransport`): Standard cross-OS OpenSSH transport on
    macOS/Linux using `ssh` in `PATH`, `~/.ssh/config` aliases, and outbound
    `ssh -L` port forwarding — zero corporate relay or certificate helpers.
  - Layer 2 (`select_transport_backend` hook): Strictly when `os.name != "nt"`,
    `GEMCAD_EXTERNAL_MODE` is NOT set, and
    `optional_enterprise_overlay/corp_transport.py`
    is dynamically importable, delegates Linux-to-gWindows corporate bridging
    to that overlay. Otherwise never emits corporate remediation.
"""

from __future__ import annotations

import abc
from collections.abc import Callable, Mapping, Sequence
import hmac
import importlib
import ipaddress
import os
import pathlib
import re
import secrets
import shutil
import socket
import stat
import subprocess
from typing import Any

import secret_store

_TRUTHY_VALUES = frozenset({"1", "true", "yes", "on"})
_CORP_OVERLAY_PKG = "optional_enterprise_overlay"
_CORP_OVERLAY_MOD = "corp_transport"
_CORP_OVERLAY_CANDIDATES: tuple[str, ...] = (
    (
        "google3.learning.gemini.infotasks.physical_engineering.gemcad."
        f"{_CORP_OVERLAY_PKG}.{_CORP_OVERLAY_MOD}"
    ),
    f"{_CORP_OVERLAY_PKG}.{_CORP_OVERLAY_MOD}",
)
_LOOPBACK_TOKEN_FILENAME = "loopback_worker.token"
_LOOPBACK_TOKEN_HEADER = "X-GemCAD-Token"
_LOOPBACK_TOKEN_ENV_KEYS = ("GEMCAD_DAEMON_TOKEN", "GEMCAD_LOOPBACK_TOKEN")
_LOOPBACK_DATA_DIR_ENV_KEYS = (
    "GEMCAD_DATA_DIR",
    "ANTIGRAVITY_PLUGIN_DATA",
    "PLUGIN_DATA",
)


def read_loopback_token_file(
    path_str: str | os.PathLike[str],
    *,
    raise_on_symlink: bool = False,
    encoding: str = "utf-8-sig",
) -> str:
  """Reads a bounded single-line loopback token from a regular file."""
  token_path = os.fspath(path_str) if path_str else ""
  if not token_path:
    return ""
  if os.path.islink(token_path):
    if raise_on_symlink:
      raise secret_store.SecretStoreError(
          f"Refusing to read symlinked loopback token file: {token_path}"
      )
    return ""
  flags = (
      os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
  )
  try:
    fd = os.open(token_path, flags)
  except OSError as exc:
    if raise_on_symlink and os.path.islink(token_path):
      raise secret_store.SecretStoreError(
          f"Refusing to read symlinked loopback token file: {token_path}"
      ) from exc
    return ""
  try:
    if not stat.S_ISREG(os.fstat(fd).st_mode):
      return ""
    raw = os.read(fd, 4097)
  except OSError:
    return ""
  finally:
    try:
      os.close(fd)
    except OSError:
      pass
  if len(raw) > 4096:
    return ""
  try:
    val = raw.decode(encoding).strip()
  except UnicodeDecodeError:
    return ""
  return val if val and "\r" not in val and "\n" not in val else ""


def loopback_auth_headers(
    environ: Mapping[str, str] | None = None,
    *,
    env_keys: Sequence[str] = _LOOPBACK_TOKEN_ENV_KEYS,
) -> dict[str, str]:
  """Builds read-only `X-GemCAD-Token` headers from env or token file."""
  eff_env = os.environ if environ is None else environ
  for env_key in env_keys:
    val = (eff_env.get(env_key) or "").strip()
    if val and "\r" not in val and "\n" not in val:
      return {_LOOPBACK_TOKEN_HEADER: val}
  token_path = (eff_env.get("GEMCAD_LOOPBACK_TOKEN_PATH") or "").strip()
  if token_path:
    val = read_loopback_token_file(token_path)
    return {_LOOPBACK_TOKEN_HEADER: val} if val else {}
  for data_dir_key in _LOOPBACK_DATA_DIR_ENV_KEYS:
    data_dir = (eff_env.get(data_dir_key) or "").strip()
    if data_dir:
      candidate = os.path.join(
          os.path.expanduser(data_dir), _LOOPBACK_TOKEN_FILENAME
      )
      val = read_loopback_token_file(candidate)
      return {_LOOPBACK_TOKEN_HEADER: val} if val else {}
  if os.name == "nt":
    home_dir = (
        (eff_env.get("USERPROFILE") or eff_env.get("HOME") or "").strip()
        if environ is not None
        else os.path.expanduser("~")
    )
    win_candidates: list[str] = []
    if home_dir:
      win_candidates.append(
          os.path.join(
              home_dir, ".config", "antigravity_cad", _LOOPBACK_TOKEN_FILENAME
          )
      )
    local_app_data = (eff_env.get("LOCALAPPDATA") or "").strip()
    if local_app_data:
      win_candidates.append(
          os.path.join(
              os.path.expanduser(local_app_data),
              "GemCAD",
              _LOOPBACK_TOKEN_FILENAME,
          )
      )
    elif home_dir:
      win_candidates.append(
          os.path.join(
              home_dir,
              "AppData",
              "Local",
              "GemCAD",
              _LOOPBACK_TOKEN_FILENAME,
          )
      )
    for candidate in win_candidates:
      val = read_loopback_token_file(candidate)
      if val:
        return {_LOOPBACK_TOKEN_HEADER: val}
  return {}


_MAX_SSH_HOST_LEN = 253
_SSH_USER_RE = re.compile(r"^[A-Za-z0-9._-]+\Z")
_SSH_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_SSH_IPV6_RE = re.compile(r"^[0-9A-Fa-f:]+(?:%[A-Za-z0-9._-]+)?\Z")


def _normalize_ssh_ipv6(host_part: str) -> str | None:
  """Validates a plain or bracketed IPv6 literal and returns the bare IPv6."""
  inner = (
      host_part[1:-1]
      if host_part.startswith("[") and host_part.endswith("]")
      else host_part
  )
  if not inner or ":" not in inner or not _SSH_IPV6_RE.fullmatch(inner):
    return None
  try:
    ipaddress.IPv6Address(inner)
  except ValueError:
    return None
  return inner


def validate_ssh_host(host: str) -> str:
  """Validates an OpenSSH host or alias target against option/control injection.

  Enforces a strict allowlist: rejects `://` URI syntax, at most one `@`
  splitting into non-empty `(user, host)`, neither starting with `-`, with
  `user` matching `[A-Za-z0-9._-]+` and `host` matching a hostname/IPv4
  allowlist or valid plain/bracketed IPv6 literal (stripping enclosing `[...]`
  since bare OpenSSH operands do not accept bracketed IPv6 without `ssh://`).

  Args:
    host: Candidate SSH host, `~/.ssh/config` alias, IP literal, or `user@host`.

  Returns:
    The validated (and for bracketed IPv6, unbracketed) host string.

  Raises:
    ValueError: If `host` violates the allowlist or length limit.
  """
  target = str(host or "")
  if (
      not target
      or len(target) > _MAX_SSH_HOST_LEN
      or "://" in target
      or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in target)
  ):
    raise ValueError(f"Invalid SSH host: {host!r}.")
  user_part = ""
  if "@" in target:
    parts = target.split("@")
    if len(parts) != 2:
      raise ValueError(f"Invalid SSH host: {host!r}.")
    user_part, host_part = parts
    if (
        not user_part
        or user_part.startswith("-")
        or not _SSH_USER_RE.fullmatch(user_part)
    ):
      raise ValueError(f"Invalid SSH host: {host!r}.")
  else:
    host_part = target
  if not host_part or host_part.startswith("-"):
    raise ValueError(f"Invalid SSH host: {host!r}.")
  if _SSH_HOST_RE.fullmatch(host_part):
    return target
  bare_ipv6 = _normalize_ssh_ipv6(host_part)
  if bare_ipv6 is not None:
    return f"{user_part}@{bare_ipv6}" if user_part else bare_ipv6
  raise ValueError(f"Invalid SSH host: {host!r}.")


def is_external_mode(env: Mapping[str, str] | None = None) -> bool:
  """Returns True when GemCAD is running in external (zero-corp) mode."""
  eff_env = os.environ if env is None else env
  raw = str(eff_env.get("GEMCAD_EXTERNAL_MODE") or "").strip().lower()
  return raw in _TRUTHY_VALUES


class TransportBackend(abc.ABC):
  """Abstract transport backend contract for GemCAD desktop CAD workers."""

  @property
  @abc.abstractmethod
  def name(self) -> str:
    """Short canonical backend identifier."""

  @property
  @abc.abstractmethod
  def layer(self) -> str:
    """Connectivity layer identifier (`layer_1a_*`, `layer_1b_*`, `layer_2_*`)."""

  @property
  def is_corp_overlay(self) -> bool:
    """Returns True only for the dynamically loaded Layer 2 corp overlay."""
    return False

  @abc.abstractmethod
  def resolve_worker_ports(
      self,
      suite_name: str,
      local_ports: Sequence[int],
      remote_base_port: int,
  ) -> tuple[int, ...]:
    """Resolves local loopback worker ports for `suite_name`."""

  @abc.abstractmethod
  def ensure_tunnel(self, cfg: Any, *, adapter: str = "") -> dict[str, Any]:
    """Ensures transport connectivity to the CAD host."""

  @abc.abstractmethod
  def ensure_port_forwards(
      self,
      cfg: Any,
      local_ports: Sequence[int],
      remote_base_port: int,
      *,
      extra_port_pairs: Sequence[tuple[int, int]] = (),
      timeout_s: float = 4.0,
      skip_if_open_fn: Callable[[int], bool] | None = None,
      fail_fast_on_socket_err: bool = True,
      run_fn: Callable[..., Any] | None = None,
  ) -> dict[str, Any]:
    """Ensures loopback port forwarding (or direct local ports on Windows)."""

  @abc.abstractmethod
  def build_unreachable_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    """Returns user-facing remediation when CAD workers are unreachable."""

  @abc.abstractmethod
  def build_auth_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    """Returns user-facing remediation for transport authentication issues."""

  def status_metadata(self) -> dict[str, Any]:
    """Returns non-sensitive metadata describing this transport backend."""
    return {
        "backend": self.name,
        "layer": self.layer,
        "is_corp_overlay": self.is_corp_overlay,
        "external_mode": is_external_mode(),
    }


def _is_loopback_port_open(port: int, timeout_s: float = 0.1) -> bool:
  try:
    with socket.create_connection(
        ("127.0.0.1", int(port)), timeout=max(0.02, float(timeout_s))
    ):
      return True
  except OSError:
    return False


class LocalWindowsTransport(TransportBackend):
  """Layer 1a default transport on Windows (`127.0.0.1` + owner-only token)."""

  def __init__(
      self,
      *,
      data_dir: str | os.PathLike[str] | None = None,
      env: Mapping[str, str] | None = None,
  ) -> None:
    self._data_dir = secret_store.resolve_data_dir(
        data_dir, env=env, platform_name="win32"
    )
    self._token_path = self._data_dir / _LOOPBACK_TOKEN_FILENAME

  @property
  def name(self) -> str:
    return "local_windows"

  @property
  def layer(self) -> str:
    return "layer_1a_local_windows"

  @property
  def token_path(self) -> pathlib.Path:
    """Path to the owner-only loopback daemon authentication token file."""
    return self._token_path

  @staticmethod
  def _read_regular_token_file(
      path: pathlib.Path, *, raise_on_symlink: bool = False
  ) -> str:
    """Reads a bounded regular token file without following symlinks."""
    return read_loopback_token_file(
        path, raise_on_symlink=raise_on_symlink, encoding="ascii"
    )

  def load_or_create_loopback_token(self) -> str:
    """Loads or generates an owner-only (`0600`) loopback bearer token."""
    existing = self._read_regular_token_file(
        self._token_path, raise_on_symlink=True
    )
    if len(existing) >= 32:
      return existing
    token = secrets.token_urlsafe(32)
    secret_store.write_private_bytes(
        self._token_path, (token + "\n").encode("ascii")
    )
    return token

  def build_auth_headers(self) -> dict[str, str]:
    """Returns loopback HTTP auth headers for local Windows CAD workers."""
    token = self.load_or_create_loopback_token()
    return {
        "Authorization": f"Bearer {token}",
        _LOOPBACK_TOKEN_HEADER: token,
    }

  def verify_token(self, provided_token: str) -> bool:
    """Constant-time verification of a loopback worker auth token."""
    if not provided_token:
      return False
    expected = self._read_regular_token_file(self._token_path)
    if not expected:
      return False
    return hmac.compare_digest(provided_token.strip(), expected)

  def resolve_worker_ports(
      self,
      suite_name: str,
      local_ports: Sequence[int],
      remote_base_port: int,
  ) -> tuple[int, ...]:
    del suite_name
    count = max(1, len(local_ports))
    return tuple(int(remote_base_port) + idx for idx in range(count))

  def ensure_tunnel(self, cfg: Any, *, adapter: str = "") -> dict[str, Any]:
    del cfg
    return {
        "ssh_ready": True,
        "mode": "local_windows_loopback",
        "transport": self.name,
        "layer": self.layer,
        "adapter": adapter,
        "uses_ssh": False,
        "loopback_host": "127.0.0.1",
    }

  def ensure_port_forwards(
      self,
      cfg: Any,
      local_ports: Sequence[int],
      remote_base_port: int,
      *,
      extra_port_pairs: Sequence[tuple[int, int]] = (),
      timeout_s: float = 4.0,
      skip_if_open_fn: Callable[[int], bool] | None = None,
      fail_fast_on_socket_err: bool = True,
      run_fn: Callable[..., Any] | None = None,
  ) -> dict[str, Any]:
    del cfg, timeout_s, skip_if_open_fn, fail_fast_on_socket_err, run_fn
    ports = list(self.resolve_worker_ports("", local_ports, remote_base_port))
    for _, remote_p in extra_port_pairs:
      if int(remote_p) not in ports:
        ports.append(int(remote_p))
    return {
        "forwarded": True,
        "mode": "local_windows_loopback",
        "transport": self.name,
        "ports": ports,
        "uses_ssh": False,
    }

  def build_unreachable_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    del host
    clean_adapter = (adapter_name or "cad").strip().lower()
    suffix = f" ({detail})" if detail else ""
    return (
        f"Local Windows {clean_adapter} worker daemon on 127.0.0.1 is"
        f" unreachable{suffix}. Start the local CAD worker daemon or run"
        f" gemcad_setup(adapter={clean_adapter!r}) on this Windows machine."
    )

  def build_auth_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    del host
    clean_adapter = (adapter_name or "cad").strip().lower()
    suffix = f" ({detail})" if detail else ""
    return (
        f"Local Windows loopback authentication failed for {clean_adapter}"
        f"{suffix}. Restart the local worker daemon so it reloads"
        f" {self._token_path.name}."
    )

  def status_metadata(self) -> dict[str, Any]:
    return {
        **super().status_metadata(),
        "uses_ssh": False,
        "loopback_host": "127.0.0.1",
        "token_configured": self._token_path.is_file(),
    }


class StandardSshTransport(TransportBackend):
  """Layer 1b cross-OS OpenSSH transport (`ssh` in PATH + `~/.ssh/config`)."""

  def __init__(
      self,
      *,
      which_fn: Callable[[str], str | None] | None = None,
      run_fn: Callable[..., subprocess.CompletedProcess[str]] | None = None,
      ssh_config_path: str = "",
  ) -> None:
    self._which = shutil.which if which_fn is None else which_fn
    self._run = subprocess.run if run_fn is None else run_fn
    self._ssh_config_path = ssh_config_path

  @property
  def name(self) -> str:
    return "standard_ssh"

  @property
  def layer(self) -> str:
    return "layer_1b_standard_ssh"

  def _find_ssh_bin(self) -> str | None:
    return self._which("ssh")

  def _base_ssh_args(self, ssh_bin: str) -> list[str]:
    cmd = [ssh_bin]
    if self._ssh_config_path:
      cmd.extend(["-F", os.path.expanduser(self._ssh_config_path)])
    return cmd

  def resolve_worker_ports(
      self,
      suite_name: str,
      local_ports: Sequence[int],
      remote_base_port: int,
  ) -> tuple[int, ...]:
    del suite_name
    if local_ports:
      return tuple(int(p) for p in local_ports)
    return (int(remote_base_port),)

  def ensure_tunnel(self, cfg: Any, *, adapter: str = "") -> dict[str, Any]:
    raw_host = str(getattr(cfg, "windows_host", "") or "")
    if not raw_host.strip():
      return {
          "ssh_ready": False,
          "mode": "unconfigured",
          "transport": self.name,
          "adapter": adapter,
          "needs_setup": True,
          "error": self.build_unreachable_remediation(
              adapter_name=adapter, host=""
          ),
      }
    try:
      host = validate_ssh_host(raw_host)
    except ValueError as exc:
      return {
          "ssh_ready": False,
          "mode": "invalid_host",
          "transport": self.name,
          "adapter": adapter,
          "error": str(exc),
      }
    ssh_bin = self._find_ssh_bin()
    if not ssh_bin:
      return {
          "ssh_ready": False,
          "mode": "ssh_missing",
          "transport": self.name,
          "adapter": adapter,
          "windows_host": host,
          "error": (
              "OpenSSH client (`ssh`) was not found in PATH. Install OpenSSH"
              " and configure key authentication in ~/.ssh/config."
          ),
      }
    cmd = [
        *self._base_ssh_args(ssh_bin),
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "--",
        host,
        "echo",
        "gemcad_ssh_ok",
    ]
    try:
      proc = self._run(
          cmd,
          capture_output=True,
          text=True,
          timeout=8.0,
          check=False,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      return {
          "ssh_ready": False,
          "mode": "standard_ssh_error",
          "transport": self.name,
          "adapter": adapter,
          "windows_host": host,
          "errors": [str(exc)],
          "error": self.build_unreachable_remediation(
              adapter_name=adapter, host=host, detail=str(exc)
          ),
      }
    if proc.returncode == 0:
      return {
          "ssh_ready": True,
          "mode": "standard_ssh",
          "transport": self.name,
          "adapter": adapter,
          "windows_host": host,
      }
    err_detail = (proc.stderr or proc.stdout or "").strip()
    auth_fail = any(
        tok in err_detail.lower()
        for tok in ("permission denied", "publickey", "authentication failed")
    )
    if auth_fail:
      error_msg = self.build_auth_remediation(
          adapter_name=adapter, host=host, detail=err_detail
      )
    else:
      error_msg = self.build_unreachable_remediation(
          adapter_name=adapter, host=host, detail=err_detail
      )
    out: dict[str, Any] = {
        "ssh_ready": False,
        "mode": "standard_ssh_disconnected",
        "transport": self.name,
        "adapter": adapter,
        "windows_host": host,
        "errors": [err_detail] if err_detail else [],
        "needs_ssh_auth": auth_fail,
        "error": error_msg,
    }
    return out

  def ensure_port_forwards(
      self,
      cfg: Any,
      local_ports: Sequence[int],
      remote_base_port: int,
      *,
      extra_port_pairs: Sequence[tuple[int, int]] = (),
      timeout_s: float = 4.0,
      skip_if_open_fn: Callable[[int], bool] | None = None,
      fail_fast_on_socket_err: bool = True,
      run_fn: Callable[..., Any] | None = None,
  ) -> dict[str, Any]:
    raw_host = str(getattr(cfg, "windows_host", "") or "")
    if getattr(cfg, "is_local_windows", False) or not raw_host.strip():
      return {
          "forwarded": False,
          "mode": "standard_ssh",
          "reason": "local_or_unconfigured",
      }
    try:
      host = validate_ssh_host(raw_host)
    except ValueError as exc:
      return {
          "forwarded": False,
          "mode": "standard_ssh",
          "reason": "invalid_host",
          "error": str(exc),
      }
    ssh_bin = self._find_ssh_bin()
    if not ssh_bin:
      return {
          "forwarded": False,
          "mode": "standard_ssh",
          "reason": "ssh_not_in_path",
      }
    runner = self._run if run_fn is None else run_fn
    sock = os.path.expanduser(str(getattr(cfg, "ssh_control_socket", "") or ""))
    use_control_sock = bool(sock and os.path.exists(sock))

    pairs: list[tuple[int, int]] = [
        (int(lport), int(remote_base_port) + idx)
        for idx, lport in enumerate(local_ports)
    ]
    pairs.extend((int(lp), int(rp)) for lp, rp in extra_port_pairs)
    open_check = (
        _is_loopback_port_open if skip_if_open_fn is None else skip_if_open_fn
    )

    forwarded: list[int] = []
    pending_pairs: list[tuple[int, int]] = []
    for lport, rport in pairs:
      if open_check(lport):
        forwarded.append(lport)
      else:
        pending_pairs.append((lport, rport))

    if not pending_pairs:
      return {
          "forwarded": bool(forwarded),
          "mode": "standard_ssh",
          "ports": forwarded,
      }

    timed_out = False
    if use_control_sock:
      for lport, rport in pending_pairs:
        cmd = [
            *self._base_ssh_args(ssh_bin),
            "-S",
            sock,
            "-o",
            "ControlMaster=no",
            "-o",
            "BatchMode=yes",
            "-O",
            "forward",
            "-L",
            f"127.0.0.1:{lport}:127.0.0.1:{rport}",
            "--",
            host,
        ]
        try:
          proc = runner(
              cmd,
              check=False,
              capture_output=True,
              text=True,
              timeout=timeout_s,
          )
        except subprocess.TimeoutExpired:
          timed_out = True
          break
        except (OSError, subprocess.SubprocessError):
          break
        if proc.returncode == 0:
          forwarded.append(lport)
        elif fail_fast_on_socket_err:
          err_low = f"{proc.stderr or ''} {proc.stdout or ''}".lower()
          if any(
              m in err_low
              for m in (
                  "control socket connect",
                  "no such file",
                  "connection refused",
              )
          ):
            break
    else:
      cmd = [
          *self._base_ssh_args(ssh_bin),
          "-N",
          "-f",
          "-o",
          "BatchMode=yes",
          "-o",
          "ExitOnForwardFailure=yes",
          "-o",
          "ServerAliveInterval=10",
          "-o",
          "ServerAliveCountMax=3",
      ]
      for lport, rport in pending_pairs:
        cmd.extend(["-L", f"127.0.0.1:{lport}:127.0.0.1:{rport}"])
      cmd.extend(["--", host])
      try:
        proc = runner(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        if proc.returncode == 0:
          forwarded.extend(lp for lp, _ in pending_pairs)
      except subprocess.TimeoutExpired:
        timed_out = True
      except (OSError, subprocess.SubprocessError):
        pass

    out: dict[str, Any] = {
        "forwarded": bool(forwarded),
        "mode": "standard_ssh",
        "ports": forwarded,
    }
    if use_control_sock:
      out["socket"] = sock
    if timed_out:
      out["timed_out"] = True
    return out

  def build_unreachable_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    clean_adapter = (adapter_name or "cad").strip().lower()
    if not host:
      return (
          f"No remote CAD workstation is configured for {clean_adapter}. Add a"
          " host alias in ~/.ssh/config and run"
          f" gemcad_setup(adapter={clean_adapter!r}, workstation='<ssh-host>'),"
          " or run GemCAD directly on Windows for zero-SSH local mode."
      )
    suffix = f" ({detail})" if detail else ""
    return (
        f"Could not reach {clean_adapter} worker on {host} over OpenSSH"
        f"{suffix}. Verify `ssh {host}` works in your terminal and that the CAD"
        " worker daemon is running on that workstation."
    )

  def build_auth_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    clean_adapter = (adapter_name or "cad").strip().lower()
    target = host or "<ssh-host>"
    suffix = f" ({detail})" if detail else ""
    return (
        f"OpenSSH authentication to {target} failed for {clean_adapter}"
        f"{suffix}. Load your SSH key (`ssh-add`) or verify your Host entry in"
        f" ~/.ssh/config so `ssh {target}` connects non-interactively."
    )

  def status_metadata(self) -> dict[str, Any]:
    return {
        **super().status_metadata(),
        "uses_ssh": True,
        "ssh_available": bool(self._find_ssh_bin()),
    }


def try_load_corp_transport_overlay(
    import_fn: Callable[[str], Any] | None = None,
) -> Any | None:
  """Dynamically imports `optional_enterprise_overlay/corp_transport.py` if present.

  Uses runtime `importlib.import_module` with zero static AST imports so the
  core module cleanly builds and runs when `optional_enterprise_overlay/` is omitted
  from external plugin distributions.

  Args:
    import_fn: Optional `importlib.import_module` override for testing.

  Returns:
    Imported overlay module when present, or `None` when absent.
  """
  loader = importlib.import_module if import_fn is None else import_fn
  for mod_path in _CORP_OVERLAY_CANDIDATES:
    try:
      return loader(mod_path)
    except ImportError:
      continue
  return None


class _CorpOverlayTransportProxy(TransportBackend):
  """Wraps a dynamically loaded Layer 2 corp transport overlay implementation."""

  def __init__(self, delegate: Any) -> None:
    self._delegate = delegate

  @property
  def name(self) -> str:
    return str(getattr(self._delegate, "name", "optional_enterprise_overlay"))

  @property
  def layer(self) -> str:
    return str(getattr(self._delegate, "layer", "layer_2_corp_overlay"))

  @property
  def is_corp_overlay(self) -> bool:
    return True

  def resolve_worker_ports(
      self,
      suite_name: str,
      local_ports: Sequence[int],
      remote_base_port: int,
  ) -> tuple[int, ...]:
    ports = self._delegate.resolve_worker_ports(
        suite_name, local_ports, remote_base_port
    )
    return tuple(int(p) for p in ports)

  def ensure_tunnel(self, cfg: Any, *, adapter: str = "") -> dict[str, Any]:
    return dict(self._delegate.ensure_tunnel(cfg, adapter=adapter))

  def ensure_port_forwards(
      self,
      cfg: Any,
      local_ports: Sequence[int],
      remote_base_port: int,
      *,
      extra_port_pairs: Sequence[tuple[int, int]] = (),
      timeout_s: float = 4.0,
      skip_if_open_fn: Callable[[int], bool] | None = None,
      fail_fast_on_socket_err: bool = True,
      run_fn: Callable[..., Any] | None = None,
  ) -> dict[str, Any]:
    return dict(
        self._delegate.ensure_port_forwards(
            cfg,
            local_ports,
            remote_base_port,
            extra_port_pairs=extra_port_pairs,
            timeout_s=timeout_s,
            skip_if_open_fn=skip_if_open_fn,
            fail_fast_on_socket_err=fail_fast_on_socket_err,
            run_fn=run_fn,
        )
    )

  def build_unreachable_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    return str(
        self._delegate.build_unreachable_remediation(
            adapter_name=adapter_name, host=host, detail=detail
        )
    )

  def build_auth_remediation(
      self,
      *,
      adapter_name: str,
      host: str = "",
      detail: str = "",
  ) -> str:
    return str(
        self._delegate.build_auth_remediation(
            adapter_name=adapter_name, host=host, detail=detail
        )
    )

  def status_metadata(self) -> dict[str, Any]:
    extra = (
        dict(self._delegate.status_metadata())
        if hasattr(self._delegate, "status_metadata")
        else {}
    )
    return {
        **super().status_metadata(),
        **extra,
        "is_corp_overlay": True,
    }


def select_transport_backend(
    *,
    config: Any = None,
    os_name: str | None = None,
    external_mode: bool | None = None,
    env: Mapping[str, str] | None = None,
    data_dir: str | os.PathLike[str] | None = None,
    corp_overlay_loader: Callable[[], Any | None] | None = None,
) -> TransportBackend:
  """Selects the active connectivity layer according to external-first rules.

  Selection order:
    1. Layer 1a (`LocalWindowsTransport`): Always selected on `os.name == "nt"`
       (or when `config.is_local_windows` is True) for BOTH external AND
       internal sessions.
    2. Layer 2 (`optional_enterprise_overlay/corp_transport.py`): Selected ONLY when
       `os.name != "nt"`, `GEMCAD_EXTERNAL_MODE` is NOT set, and the corp
       overlay module is dynamically importable.
    3. Layer 1b (`StandardSshTransport`): Selected on macOS/Linux whenever in
       external mode or when the internal corp overlay is absent.

  Args:
    config: Optional `GemCadConfig`-like object.
    os_name: Optional `os.name` override for testing.
    external_mode: Optional explicit external-mode override.
    env: Optional environment mapping override.
    data_dir: Optional `${PLUGIN_DATA}` directory for Windows loopback token.
    corp_overlay_loader: Optional callable returning an overlay module or None.

  Returns:
    Concrete `TransportBackend` instance.
  """
  eff_os = os.name if os_name is None else os_name
  eff_external = (
      is_external_mode(env) if external_mode is None else bool(external_mode)
  )

  if eff_os == "nt" or bool(getattr(config, "is_local_windows", False)):
    return LocalWindowsTransport(data_dir=data_dir, env=env)

  if not eff_external:
    loader = (
        try_load_corp_transport_overlay
        if corp_overlay_loader is None
        else corp_overlay_loader
    )
    overlay_mod = loader()
    if overlay_mod is not None:
      factory = getattr(overlay_mod, "create_corp_transport_backend", None)
      if callable(factory):
        backend = factory(config=config)
        if isinstance(backend, TransportBackend):
          return backend
        return _CorpOverlayTransportProxy(backend)
      backend_cls = getattr(overlay_mod, "CorpTransportBackend", None)
      if backend_cls is not None:
        backend = backend_cls()
        if isinstance(backend, TransportBackend):
          return backend
        return _CorpOverlayTransportProxy(backend)

  return StandardSshTransport()
