"""NXOpen 2412 Python error enricher helper (shared by host and Windows daemon)."""


def enrich_nxopen_error_message(
    error_msg,
    traceback_text="",
    user_src="",
):
  """Appends actionable infra remediation hints to raw NXOpen errors."""
  del traceback_text, user_src
  base_msg = str(error_msg or "")
  if not base_msg or "| Hint:" in base_msg:
    return base_msg
  low_msg = base_msg.lower()
  if "memory access violation" in low_msg:
    return (
        f"{base_msg} | Hint: An NXOpen 'memory access violation' typically"
        " occurs when passing a null/stale tag or calling a UF/NXOpen method"
        " on a closed part or destroyed builder. Verify workPart and object"
        " tags are valid/non-null and keep builder.Destroy() in a finally"
        " block without reusing the builder afterwards."
    )
  if "user abort" in low_msg:
    return (
        f"{base_msg} | Hint: NXOpen raised 'User abort', typically because a"
        " Teamcenter or NX modal/progress dialog was cancelled or interrupted"
        " during live execution. Check for active Teamcenter or NX prompts in"
        " ugraf.exe, or re-run with headless=True for native local .prt parts."
    )
  if "winerror 32" in low_msg or (
      "being used by another process" in low_msg
      and ("permissionerror" in low_msg or "winerror" in low_msg)
  ):
    return (
        f"{base_msg} | Hint: Windows raised `[WinError 32]` because the target"
        " file is locked by NX (`ugraf.exe`) or another process; wait for"
        " pending save/export completion or write to a fresh unique filename."
    )
  return base_msg
