"""Shared Win32 private-directory ACL, reparse-guard, and atomic-write helpers.

Prepended into standalone Windows Altium remote scripts
(`altium_detached_x2_spawn.py`, `altium_live_dispatch.py`,
`altium_live_install.py`) via `script_loader.render_python_script(...,
preamble_sources=...)`. Pure stdlib with zero external dependencies.
"""

from __future__ import annotations

import ctypes
import os
import stat
import tempfile

__all__ = (
    "_FILE_ATTRIBUTE_REPARSE_POINT",
    "is_unc_or_device_path",
    "_is_unc_or_device_path",
    "is_reparse_or_symlink",
    "_is_reparse_or_symlink",
    "validate_ancestors_no_reparse",
    "_validate_ancestors_no_reparse",
    "assert_safe_target_file",
    "_assert_safe_target_file",
    "atomic_write_bytes",
    "_atomic_write_bytes",
    "enforce_windows_private_dir_acl",
    "_enforce_windows_private_dir_acl",
    "mkdir_private",
    "_mkdir_private",
)

_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400


def is_unc_or_device_path(raw_path: str) -> bool:
  """Returns True for UNC, mixed-slash network, or Win32/NT device paths."""
  norm = raw_path.strip().replace("/", "\\")
  low = norm.lower()
  return (
      norm.startswith("\\\\")
      or low.startswith("\\??\\")
      or low.startswith("\\device\\")
  )


def is_reparse_or_symlink(st: os.stat_result) -> bool:
  """Returns True for POSIX symlinks and Windows symlinks/NTFS junctions."""
  attrs = int(getattr(st, "st_file_attributes", 0) or 0)
  return (
      stat.S_ISLNK(st.st_mode)
      or bool(int(getattr(st, "st_reparse_tag", 0) or 0))
      or bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)
  )


def validate_ancestors_no_reparse(path: str) -> None:
  """Rejects symlinks/reparse points on any existing ancestor of `path`."""
  abs_p = os.path.abspath(path)
  ancestors: list[str] = []
  cur = os.path.dirname(abs_p)
  while cur and cur != os.path.dirname(cur):
    ancestors.append(cur)
    cur = os.path.dirname(cur)
  for anc in reversed(ancestors):
    try:
      ast_st = os.lstat(anc)
    except FileNotFoundError:
      break
    if _is_reparse_or_symlink(ast_st) or not stat.S_ISDIR(ast_st.st_mode):
      raise PermissionError(
          f"Refusing symlink/non-directory ancestor path: {anc!r}"
      )


def assert_safe_target_file(path: str) -> None:
  """Raises `PermissionError` if `path` exists as a symlink/reparse/non-file."""
  try:
    st = os.lstat(path)
  except FileNotFoundError:
    return
  if _is_reparse_or_symlink(st) or not stat.S_ISREG(st.st_mode):
    raise PermissionError(
        f"Refusing symlink/reparse/non-regular file: {path!r}"
    )


def atomic_write_bytes(
    target_path: str, data: bytes, *, prefix: str = ".gemcad_tmp_"
) -> None:
  """Atomically replaces `target_path` via temp file (`0o600`) + `os.replace`."""
  _assert_safe_target_file(target_path)
  parent = os.path.dirname(os.path.abspath(target_path))
  fd, tmp_path = tempfile.mkstemp(prefix=prefix, dir=parent)
  try:
    try:
      if os.name != "nt":
        os.fchmod(fd, 0o600)
      with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    except BaseException:
      try:
        os.close(fd)
      except OSError:
        pass
      raise
    _assert_safe_target_file(target_path)
    os.replace(tmp_path, target_path)
  except BaseException:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise


def enforce_windows_private_dir_acl(path: str) -> None:
  """Verifies exact owner SID and atomically sets owner-only DACL via Win32."""
  win_dll = getattr(ctypes, "WinDLL", None)
  if win_dll is None:
    raise PermissionError("Win32 ctypes.WinDLL unavailable on Windows.")
  k32 = win_dll("kernel32", use_last_error=True)
  adv = win_dll("advapi32", use_last_error=True)
  c_void_p = ctypes.c_void_p
  c_uint32 = ctypes.c_uint32
  c_int = ctypes.c_int

  k32.GetCurrentProcess.argtypes = []
  k32.GetCurrentProcess.restype = c_void_p
  k32.CloseHandle.argtypes = [c_void_p]
  k32.CloseHandle.restype = c_int
  k32.LocalFree.argtypes = [c_void_p]
  k32.LocalFree.restype = c_void_p

  adv.OpenProcessToken.argtypes = [c_void_p, c_uint32, ctypes.POINTER(c_void_p)]
  adv.OpenProcessToken.restype = c_int
  adv.GetTokenInformation.argtypes = [
      c_void_p,
      c_uint32,
      c_void_p,
      c_uint32,
      ctypes.POINTER(c_uint32),
  ]
  adv.GetTokenInformation.restype = c_int
  adv.EqualSid.argtypes = [c_void_p, c_void_p]
  adv.EqualSid.restype = c_int
  adv.ConvertSidToStringSidW.argtypes = [c_void_p, ctypes.POINTER(c_void_p)]
  adv.ConvertSidToStringSidW.restype = c_int
  adv.GetNamedSecurityInfoW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      c_uint32,
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_void_p),
  ]
  adv.GetNamedSecurityInfoW.restype = c_uint32
  adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_uint32),
  ]
  adv.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = c_int
  adv.GetSecurityDescriptorDacl.argtypes = [
      c_void_p,
      ctypes.POINTER(c_int),
      ctypes.POINTER(c_void_p),
      ctypes.POINTER(c_int),
  ]
  adv.GetSecurityDescriptorDacl.restype = c_int
  adv.SetNamedSecurityInfoW.argtypes = [
      ctypes.c_wchar_p,
      c_uint32,
      c_uint32,
      c_void_p,
      c_void_p,
      c_void_p,
      c_void_p,
  ]
  adv.SetNamedSecurityInfoW.restype = c_uint32

  token = c_void_p(0)
  if not adv.OpenProcessToken(
      k32.GetCurrentProcess(), 0x0008, ctypes.byref(token)
  ):
    raise PermissionError("Failed to open current Windows process token.")
  owner_sd = c_void_p(0)
  sddl_sd = c_void_p(0)
  sid_wptr = c_void_p(0)
  try:
    needed = c_uint32(0)
    adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(needed))
    if not needed.value:
      raise PermissionError("Failed to query current Windows user SID.")
    buf = ctypes.create_string_buffer(needed.value)
    if not adv.GetTokenInformation(
        token, 1, buf, needed.value, ctypes.byref(needed)
    ):
      raise PermissionError("Failed to read current Windows user SID.")
    cur_sid = c_void_p.from_buffer(buf)

    owner_sid = c_void_p(0)
    rc = adv.GetNamedSecurityInfoW(
        path,
        1,  # SE_FILE_OBJECT
        0x00000001,  # OWNER_SECURITY_INFORMATION
        ctypes.byref(owner_sid),
        None,
        None,
        None,
        ctypes.byref(owner_sd),
    )
    if rc != 0 or not owner_sid.value or not adv.EqualSid(owner_sid, cur_sid):
      raise PermissionError(
          f"Directory {path!r} is not owned by the current Windows user."
      )

    if (
        not adv.ConvertSidToStringSidW(cur_sid, ctypes.byref(sid_wptr))
        or not sid_wptr.value
    ):
      raise PermissionError("Failed to format current Windows user SID.")
    sid_str = ctypes.wstring_at(sid_wptr.value)
    sddl = f"D:P(A;OICI;FA;;;{sid_str})"
    if not adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(sddl_sd), None
    ):
      raise PermissionError("Failed to build private SDDL security descriptor.")
    dacl_present = c_int(0)
    dacl_defaulted = c_int(0)
    dacl_ptr = c_void_p(0)
    if (
        not adv.GetSecurityDescriptorDacl(
            sddl_sd,
            ctypes.byref(dacl_present),
            ctypes.byref(dacl_ptr),
            ctypes.byref(dacl_defaulted),
        )
        or not dacl_present.value
    ):
      raise PermissionError("Failed to extract DACL from private SDDL.")
    # Atomic protected DACL replacement (disables inheritance, removes all
    # non-owner ACEs, grants owner-only FullControl in a single Win32 call).
    rc_set = adv.SetNamedSecurityInfoW(
        path,
        1,  # SE_FILE_OBJECT
        0x00000004 | 0x80000000,  # DACL | PROTECTED_DACL_SECURITY_INFORMATION
        None,
        None,
        dacl_ptr,
        None,
    )
    if rc_set != 0:
      raise PermissionError(
          f"SetNamedSecurityInfoW failed on {path!r} (rc={rc_set})."
      )
  finally:
    if sid_wptr.value:
      k32.LocalFree(sid_wptr)
    if sddl_sd.value:
      k32.LocalFree(sddl_sd)
    if owner_sd.value:
      k32.LocalFree(owner_sd)
    if token.value:
      k32.CloseHandle(token)


def mkdir_private(path: str) -> None:
  """Creates or validates a user-private directory (0o700 / atomic NTFS ACL)."""
  if not str(path or "").strip():
    raise PermissionError(f"Refusing empty directory path: {path!r}")
  if _is_unc_or_device_path(path):
    raise PermissionError(f"Refusing UNC/device directory path: {path!r}")
  _validate_ancestors_no_reparse(path)
  try:
    pre_st = os.lstat(path)
    if _is_reparse_or_symlink(pre_st) or not stat.S_ISDIR(pre_st.st_mode):
      raise PermissionError(f"Refusing symlink/non-directory path: {path!r}")
  except FileNotFoundError:
    os.makedirs(path, mode=0o700, exist_ok=True)
  _validate_ancestors_no_reparse(path)
  st = os.lstat(path)
  if _is_reparse_or_symlink(st) or not stat.S_ISDIR(st.st_mode):
    raise PermissionError(f"Refusing symlink/non-directory path: {path!r}")
  if os.name == "nt":
    _enforce_windows_private_dir_acl(path)
  else:
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
      raise PermissionError(
          f"Directory {path!r} owned by uid {st.st_uid}, expected"
          f" {os.getuid()}."
      )
    os.chmod(path, 0o700)


_is_unc_or_device_path = is_unc_or_device_path
_is_reparse_or_symlink = is_reparse_or_symlink
_validate_ancestors_no_reparse = validate_ancestors_no_reparse
_assert_safe_target_file = assert_safe_target_file
_atomic_write_bytes = atomic_write_bytes
_enforce_windows_private_dir_acl = enforce_windows_private_dir_acl
_mkdir_private = mkdir_private
