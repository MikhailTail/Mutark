"""Windows Autodesk Revit and Navisworks real batch export script.

Runs on local or paired Windows hosts via GemCAD Uplink or SSH Python dispatch
to execute real `.rvt`/`.rfa` exports (`ifc`, `dwg`, `dxf`, `nwc`) via desktop
Autodesk Revit (`pyrevit run`, `BatchRvt.exe`, or native Revit journal +
auto-compiled C# `IExternalApplication` add-in) and real `.nwd` exports via
Autodesk Navisworks Manage/Simulate (`FileToolsTaskRunner.exe`).

Strict real-solve & non-destructive session rules:
  - Never fabricates export files or metrics when Revit/Navisworks or a runner
    is unavailable.
  - Never terminates pre-existing user Revit/Navisworks sessions; tracks only
    the exact child process spawned by this job.
  - Cleans up any temporary `.addin` manifest after Revit exits.
"""

from __future__ import annotations

import base64
import glob
import hashlib
import importlib
import json
import os
import pathlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid
from xml.sax import saxutils

_SAFE_ID_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_REVIT_YEAR_RE = re.compile(r"Revit\s+(\d{4})", re.IGNORECASE)
_SUPPORTED_EXPORT_FORMATS = frozenset({"ifc", "dwg", "dxf", "nwc", "nwd"})
_SUPPORTED_IFC_VERSIONS = frozenset({
    "IFC4",
    "IFC4RV",
    "IFC4DTV",
    "IFC2x3",
    "IFC2x3CV2",
    "IFC2x3BFM",
    "IFC2x2",
    "Default",
})
_UNSAFE_PATH_CTRL_RE = re.compile(r"[\r\n\x00]")
_BIM_RESULT_FILENAME = "gemcad_bim_export_result.json"

_AUTODESK_LICENSE_REGISTRY_VALUES: tuple[tuple[str, str, str], ...] = (
    (
        "HKLM",
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        "ADSKFLEX_LICENSE_FILE",
    ),
    ("HKCU", r"Environment", "ADSKFLEX_LICENSE_FILE"),
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "ADSKFLEX_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "ADSKFLEX_LICENSE_FILE"),
    (
        "HKLM",
        r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
        "LM_LICENSE_FILE",
    ),
    ("HKCU", r"Environment", "LM_LICENSE_FILE"),
    ("HKLM", r"SOFTWARE\FLEXlm License Manager", "LM_LICENSE_FILE"),
    ("HKCU", r"Software\FLEXlm License Manager", "LM_LICENSE_FILE"),
)


def _resolve_license_preflight_api() -> tuple[Any, Any] | None:
  """Resolves `LicensePreflightSpec` and `check_license_preflight`."""
  spec_cls = globals().get("LicensePreflightSpec")
  check_fn = globals().get("check_license_preflight")
  if callable(spec_cls) and callable(check_fn):
    return spec_cls, check_fn
  try:
    mod = importlib.import_module("license_preflight")
  except ImportError:
    return None
  spec_cls = getattr(mod, "LicensePreflightSpec", None)
  check_fn = getattr(mod, "check_license_preflight", None)
  if callable(spec_cls) and callable(check_fn):
    return spec_cls, check_fn
  return None


def _check_bim_license_preflight(
    backend: str,
    *,
    env: dict[str, str] | None = None,
    read_registry_fn: Any = None,
    force_refresh: bool = False,
    allow_in_tests: bool = False,
    probe_fn: Any = None,
) -> dict[str, Any]:
  """Runs fail-open-when-unconfigured <1.5s FlexLM preflight for Revit/Navis.

  Strictly fails open in 0ms when `ADSKFLEX_LICENSE_FILE` and `LM_LICENSE_FILE`
  are unset in both env and registry (Autodesk ID Named-User auth).

  Args:
    backend: BIM backend label (`"revit"` or `"navisworks"`).
    env: Optional environment mapping (defaults to `os.environ`).
    read_registry_fn: Optional injectable Windows Registry reader hook.
    force_refresh: Bypass TTL cache and run fresh probes.
    allow_in_tests: Allow probing even when `TEST_TMPDIR` is set.
    probe_fn: Optional injectable `(host, port, timeout_s) -> bool` probe.

  Returns:
    Structured `license_preflight` result dictionary (`status`, `ok`,
    `reachable`, and on failure `error_code="license_unreachable"`).
  """
  api = _resolve_license_preflight_api()
  if api is None:
    return {
        "status": "skipped",
        "ok": True,
        "reachable": True,
        "suite": "autodesk",
        "backend": backend,
        "skipped_reason": "preflight_helper_unavailable",
        "checked_endpoints": [],
        "elapsed_ms": 0.0,
        "cache_hit": False,
    }
  spec_cls, check_fn = api
  spec = spec_cls(
      suite="autodesk",
      env_vars=("ADSKFLEX_LICENSE_FILE", "LM_LICENSE_FILE"),
      registry_values=_AUTODESK_LICENSE_REGISTRY_VALUES,
      default_port=27005,
      default_endpoints=(),
      allow_default_endpoints_when_unconfigured=False,
      timeout_s=1.5,
  )
  return check_fn(
      spec,
      env=env,
      read_registry_fn=read_registry_fn,
      force_refresh=force_refresh,
      allow_in_tests=allow_in_tests,
      has_live_session=False,
      probe_fn=probe_fn,
  )


_DETACHED_PYTHON_RUNNER_TEMPLATE = '''"""Detached Windows BIM export runner (zero cmd.exe shell parsing)."""

import json
import os
import pathlib
import subprocess
import sys


def main():
  spec_path = sys.argv[1]
  spec = json.loads(pathlib.Path(spec_path).read_text(encoding="utf-8"))
  cmd = list(spec["cmd"])
  run_dir = str(spec["run_dir"])
  stdout_log = str(spec["stdout_log"])
  stderr_log = str(spec["stderr_log"])
  exit_code_file = str(spec["exit_code_file"])
  cleanup_paths = list(spec.get("cleanup_paths") or [])
  env = dict(os.environ)
  env.update(spec.get("env_overrides") or {})
  rc = -1
  try:
    with (
        open(stdout_log, "w", encoding="utf-8", errors="replace") as out_f,
        open(stderr_log, "w", encoding="utf-8", errors="replace") as err_f,
    ):
      proc = subprocess.run(
          cmd,
          cwd=run_dir,
          env=env,
          stdin=subprocess.DEVNULL,
          stdout=out_f,
          stderr=err_f,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
      )
      rc = int(proc.returncode)
  finally:
    for p in cleanup_paths:
      if p and os.path.isfile(p):
        try:
          os.unlink(p)
        except OSError:
          pass
    try:
      pathlib.Path(exit_code_file).write_text(str(rc), encoding="ascii")
    except OSError:
      pass


if __name__ == "__main__":
  main()
'''

_REVIT_PYTHON_EXPORTER_TEMPLATE = '''"""GemCAD real Autodesk Revit API exporter (pyRevit / BatchRvt / Dynamo).

Reads job settings from `GEMCAD_REVIT_JOB_JSON` (or adjacent `job_config.json`)
and exports `.rvt`/`.rfa` to `.ifc`, `.dwg`, `.dxf`, or `.nwc` using real
`Autodesk.Revit.DB` APIs, verifying non-empty output on disk.
"""

import json
import os
import sys
import time
import traceback

import clr  # type: ignore

clr.AddReference("RevitAPI")
clr.AddReference("RevitAPIUI")
clr.AddReference("System")

from Autodesk.Revit import DB  # type: ignore
from Autodesk.Revit import UI  # type: ignore
import System  # type: ignore
from System.Collections.Generic import List  # type: ignore


def _is_pythonnet2_on_dotnet_core():
  """Detects Python.NET 2.x on .NET 5+ where EventHandler emit crashes."""
  try:
    if System.Environment.Version.Major < 5:
      return False
    for asm in System.AppDomain.CurrentDomain.GetAssemblies():
      name = asm.GetName()
      if name.Name == "Python.Runtime" and name.Version.Major < 3:
        return True
  except Exception:
    return False
  return False


def _auto_dismiss_dialog(sender, args):
  """Dismisses non-fatal upgrade and unresolved-reference dialogs cleanly."""
  del sender
  try:
    if hasattr(args, "OverrideResult"):
      args.OverrideResult(1)
  except Exception:
    pass


def _auto_resolve_failures(sender, args):
  """Deletes upgrade warnings and resolves resolvable failures automatically."""
  del sender
  try:
    fa = args.GetFailuresAccessor()
    if fa is None:
      return
    resolved_any = False
    unresolved_error = False
    for fma in fa.GetFailureMessages():
      try:
        if fma.GetSeverity() == DB.FailureSeverity.Warning:
          fa.DeleteWarning(fma)
        elif fma.HasResolutions() and (
            not hasattr(fa, "IsFailureResolutionPermitted")
            or fa.IsFailureResolutionPermitted(fma)
        ):
          fa.ResolveFailure(fma)
          resolved_any = True
        else:
          unresolved_error = True
      except Exception:
        unresolved_error = True
        continue
    if unresolved_error and (
        not hasattr(fa, "CanRollBackPendingTransaction")
        or fa.CanRollBackPendingTransaction()
    ):
      try:
        fho = fa.GetFailureHandlingOptions()
        fho.SetClearAfterRollback(True)
        fa.SetFailureHandlingOptions(fho)
      except Exception:
        pass
      args.SetProcessingResult(DB.FailureProcessingResult.ProceedWithRollBack)
    else:
      args.SetProcessingResult(
          DB.FailureProcessingResult.ProceedWithCommit
          if resolved_any
          else DB.FailureProcessingResult.Continue
      )
  except Exception:
    pass


def _resolve_ifc_version(version_name):
  """Maps an IFC version string to `DB.IFCVersion` enum."""
  mapping = {
      "IFC4": "IFC4",
      "IFC4RV": "IFC4RV",
      "IFC4DTV": "IFC4DTV",
      "IFC2x3": "IFC2x3",
      "IFC2x3CV2": "IFC2x3CV2",
      "IFC2x3BFM": "IFC2x3BFM",
      "IFC2x2": "IFC2x2",
      "Default": "Default",
  }
  attr = mapping.get(version_name or "IFC4", "IFC4")
  if hasattr(DB.IFCVersion, attr):
    return getattr(DB.IFCVersion, attr)
  return DB.IFCVersion.Default


def _collect_export_view_ids(doc):
  """Collects printable 3D or plan View ElementIds for DWG/DXF export."""
  view_ids = List[DB.ElementId]()
  collector = DB.FilteredElementCollector(doc).OfClass(clr.GetClrType(DB.View))
  for view in collector:
    try:
      if view.IsTemplate or not view.CanBePrinted:
        continue
      vtype = view.ViewType
      if vtype in (
          DB.ViewType.ThreeD,
          DB.ViewType.FloorPlan,
          DB.ViewType.CeilingPlan,
          DB.ViewType.DrawingSheet,
      ):
        view_ids.Add(view.Id)
    except Exception:
      continue
  return view_ids


def _safe_move_file(src_path, dst_path):
  """Moves `src_path` to `dst_path` compatibly with IronPython 2.7 and Py3."""
  if os.path.isfile(dst_path):
    os.remove(dst_path)
  os.rename(src_path, dst_path)


def _is_fresh_nonempty(path, min_mtime):
  if not os.path.isfile(path):
    return False
  try:
    return os.path.getsize(path) > 0 and os.path.getmtime(path) >= min_mtime
  except OSError:
    return False


def _verify_output_file(out_dir, base_name, ext, min_mtime=0.0):
  """Verifies a freshly exported file exists, normalizing doubled extensions."""
  dot_ext = "." + ext.lstrip(".").lower()
  target = os.path.join(out_dir, base_name + dot_ext)
  doubled = os.path.join(out_dir, base_name + dot_ext + dot_ext)
  bare = os.path.join(out_dir, base_name)
  if not _is_fresh_nonempty(target, min_mtime) and _is_fresh_nonempty(
      doubled, min_mtime
  ):
    try:
      _safe_move_file(doubled, target)
    except OSError:
      target = doubled
  elif not _is_fresh_nonempty(target, min_mtime) and _is_fresh_nonempty(
      bare, min_mtime
  ):
    try:
      _safe_move_file(bare, target)
    except OSError:
      target = bare
  if _is_fresh_nonempty(target, min_mtime):
    return target
  # For DWG/DXF multi-view exports, Revit writes `<base>-<view>.<ext>`.
  base_prefix = base_name.lower()
  matches = []
  for fname in sorted(os.listdir(out_dir)):
    fpath = os.path.join(out_dir, fname)
    low = fname.lower()
    if (
        low.startswith(base_prefix)
        and low.endswith(dot_ext)
        and _is_fresh_nonempty(fpath, min_mtime)
    ):
      matches.append((os.path.getmtime(fpath), fpath))
  matches.sort(reverse=True)
  return matches[0][1] if matches else ""


def _write_result(result_path, payload):
  """Writes UTF-8 JSON compatibly with both IronPython 2.7 and CPython 3."""
  raw = json.dumps(payload, indent=2, ensure_ascii=True).encode("utf-8")
  with open(result_path, "wb") as fh:
    fh.write(raw)


def _norm_win_path(p):
  return os.path.normcase(os.path.normpath(p or ""))


def run_export():
  cfg_path = os.environ.get("GEMCAD_REVIT_JOB_JSON", "").strip()
  if not cfg_path:
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "job_config.json")
  with open(cfg_path, "rb") as fh:
    job = json.loads(fh.read().decode("utf-8"))

  input_path = job["input_path"]
  out_dir = job["output_dir"]
  base_name = job["output_base_name"]
  export_format = job["export_format"].lower()
  ifc_version = job.get("ifc_version", "IFC4")
  result_path = job["result_json_path"]
  if not os.path.isdir(out_dir):
    os.makedirs(out_dir)

  uiapp = None
  app = None
  preopened_doc = None
  try:
    uiapp = __revit__  # type: ignore[name-defined]
    app = uiapp.Application
  except Exception:
    try:
      import revit_script_util  # type: ignore

      get_uiapp = getattr(revit_script_util, "GetUIApplication", None) or getattr(
          revit_script_util, "GetSessionUIApplication", None
      )
      if get_uiapp is not None:
        uiapp = get_uiapp()
        app = uiapp.Application
      if hasattr(revit_script_util, "GetScriptDocument"):
        preopened_doc = revit_script_util.GetScriptDocument()
    except Exception:
      pass

  if app is None:
    _write_result(
        result_path,
        {
            "ok": False,
            "error": "Unable to resolve Revit UIApplication/Application.",
        },
    )
    return

  if preopened_doc is None and uiapp is not None:
    try:
      uidoc = uiapp.ActiveUIDocument
      if uidoc is not None and uidoc.Document is not None:
        active_path = getattr(uidoc.Document, "PathName", "") or ""
        if active_path and _norm_win_path(active_path) == _norm_win_path(input_path):
          preopened_doc = uidoc.Document
    except Exception:
      preopened_doc = None

  dialog_handler = None
  failure_handler = None
  if not _is_pythonnet2_on_dotnet_core():
    if uiapp is not None:
      try:
        dialog_handler = System.EventHandler[UI.Events.DialogBoxShowingEventArgs](
            _auto_dismiss_dialog
        )
        uiapp.DialogBoxShowing += dialog_handler
      except Exception:
        dialog_handler = None
    try:
      failure_handler = System.EventHandler[
          DB.Events.FailuresProcessingEventArgs
      ](_auto_resolve_failures)
      app.FailuresProcessing += failure_handler
    except Exception:
      failure_handler = None

  doc = None
  opened_by_script = False
  try:
    if preopened_doc is not None:
      doc = preopened_doc
    else:
      is_workshared = None
      if hasattr(DB, "BasicFileInfo"):
        try:
          bfi = DB.BasicFileInfo.Extract(input_path)
          is_workshared = bool(bfi.IsWorkshared)
        except Exception:
          is_workshared = None
      if is_workshared is True:
        model_path = DB.ModelPathUtils.ConvertUserVisiblePathToModelPath(input_path)
        open_opts = DB.OpenOptions()
        open_opts.DetachFromCentralOption = (
            DB.DetachFromCentralOption.DetachAndPreserveWorksets
        )
        doc = app.OpenDocumentFile(model_path, open_opts)
      elif is_workshared is False:
        doc = app.OpenDocumentFile(input_path)
      else:
        model_path = DB.ModelPathUtils.ConvertUserVisiblePathToModelPath(input_path)
        open_opts = DB.OpenOptions()
        open_opts.DetachFromCentralOption = (
            DB.DetachFromCentralOption.DetachAndPreserveWorksets
        )
        doc = app.OpenDocumentFile(model_path, open_opts)
      opened_by_script = True

    export_min_mtime = time.time() - 2.0
    exported = False
    if export_format == "ifc":
      opts = DB.IFCExportOptions()
      opts.FileVersion = _resolve_ifc_version(ifc_version)
      opts.ExportBaseQuantities = True
      if hasattr(opts, "AddOption"):
        opts.AddOption("SpaceBoundaryLevel", "1")
      elif hasattr(opts, "SpaceBoundaries"):
        opts.SpaceBoundaries = 1
      tx = DB.Transaction(doc, "GemCAD Export IFC")
      tx.Start()
      try:
        exported = bool(doc.Export(out_dir, base_name, opts))
      finally:
        if tx.HasStarted():
          tx.RollBack()
    elif export_format == "dwg":
      opts = DB.DWGExportOptions()
      if hasattr(DB.ACADVersion, "R2018"):
        opts.FileVersion = DB.ACADVersion.R2018
      if hasattr(opts, "MergedViews"):
        opts.MergedViews = True
      view_ids = _collect_export_view_ids(doc)
      if view_ids.Count == 0:
        raise RuntimeError("No printable 3D/plan/sheet views found for DWG export.")
      exported = bool(doc.Export(out_dir, base_name, view_ids, opts))
    elif export_format == "dxf":
      opts = DB.DXFExportOptions()
      if hasattr(DB.ACADVersion, "R2018"):
        opts.FileVersion = DB.ACADVersion.R2018
      view_ids = _collect_export_view_ids(doc)
      if view_ids.Count == 0:
        raise RuntimeError("No printable 3D/plan/sheet views found for DXF export.")
      exported = bool(doc.Export(out_dir, base_name, view_ids, opts))
    elif export_format == "nwc":
      opts = DB.NavisworksExportOptions()
      if hasattr(DB.NavisworksExportScope, "Model"):
        opts.ExportScope = DB.NavisworksExportScope.Model
      doc.Export(out_dir, base_name + ".nwc", opts)
      exported = True
    else:
      raise ValueError("Unsupported Revit export_format: " + export_format)

    verified_path = _verify_output_file(
        out_dir, base_name, export_format, min_mtime=export_min_mtime
    )
    size_bytes = os.path.getsize(verified_path) if verified_path else 0
    _write_result(
        result_path,
        {
            "ok": bool(exported and verified_path and size_bytes > 0),
            "exported_api_return": bool(exported),
            "output_path": verified_path,
            "size_bytes": int(size_bytes),
            "export_format": export_format,
            "ifc_version": ifc_version if export_format == "ifc" else "",
            "revit_version": str(getattr(app, "VersionNumber", "")),
            "revit_build": str(getattr(app, "VersionBuild", "")),
            "error": (
                ""
                if (exported and verified_path and size_bytes > 0)
                else "Revit doc.Export did not produce a non-empty output file."
            ),
        },
    )
  except Exception as exc:
    _write_result(
        result_path,
        {
            "ok": False,
            "error": str(exc),
            "traceback": traceback.format_exc(),
        },
    )
  finally:
    if opened_by_script and doc is not None:
      try:
        doc.Close(False)
      except Exception:
        pass
    if uiapp is not None and dialog_handler is not None:
      try:
        uiapp.DialogBoxShowing -= dialog_handler
      except Exception:
        pass
    if app is not None and failure_handler is not None:
      try:
        app.FailuresProcessing -= failure_handler
      except Exception:
        pass


run_export()
'''

_REVIT_JOB_CFG_FILENAME = "gemcad_bim_export_job.cfg"

_REVIT_CSHARP_COMMAND_SOURCE = r"""using System;
using System.Collections.Generic;
using System.IO;
using System.Text;
using Autodesk.Revit.ApplicationServices;
using Autodesk.Revit.DB;
using Autodesk.Revit.DB.Events;
using Autodesk.Revit.UI;
using Autodesk.Revit.UI.Events;

namespace GemCadRevitBatch
{
    public class BatchExportApp : IExternalApplication
    {
        private static string EscapeJson(string s)
        {
            if (s == null) return "";
            var sb = new StringBuilder();
            foreach (char c in s)
            {
                if (c == '\\') sb.Append("\\\\");
                else if (c == '"') sb.Append("\\\"");
                else if (c == '\r') sb.Append("\\r");
                else if (c == '\n') sb.Append("\\n");
                else if (c == '\t') sb.Append("\\t");
                else sb.Append(c);
            }
            return sb.ToString();
        }

        private static void WriteResult(
            string resultPath, bool ok, string outPath, long sizeBytes,
            string fmt, string ifcVer, string revitVer, string err)
        {
            string json = "{"
                + "\"ok\":" + (ok ? "true" : "false") + ","
                + "\"output_path\":\"" + EscapeJson(outPath) + "\","
                + "\"size_bytes\":" + sizeBytes.ToString() + ","
                + "\"export_format\":\"" + EscapeJson(fmt) + "\","
                + "\"ifc_version\":\"" + EscapeJson(ifcVer) + "\","
                + "\"revit_version\":\"" + EscapeJson(revitVer) + "\","
                + "\"error\":\"" + EscapeJson(err) + "\""
                + "}";
            File.WriteAllText(resultPath, json, new UTF8Encoding(false));
        }

        private static Dictionary<string, string> ReadJobConfig(string cfgPath)
        {
            var data = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (string rawLine in File.ReadAllLines(cfgPath, Encoding.UTF8))
            {
                int idx = rawLine.IndexOf('=');
                if (idx <= 0) continue;
                string key = rawLine.Substring(0, idx).Trim();
                string val = rawLine.Substring(idx + 1).Trim();
                if (!string.IsNullOrEmpty(key)) data[key] = val;
            }
            return data;
        }

        private static IFCVersion ParseIfcVersion(string name)
        {
            IFCVersion parsed;
            if (!string.IsNullOrEmpty(name) && Enum.TryParse(name, true, out parsed))
            {
                return parsed;
            }
            return IFCVersion.IFC4;
        }

        private static ICollection<ElementId> CollectViews(Document doc)
        {
            var ids = new List<ElementId>();
            var collector = new FilteredElementCollector(doc).OfClass(typeof(View));
            foreach (Element el in collector)
            {
                View v = el as View;
                if (v == null || v.IsTemplate || !v.CanBePrinted) continue;
                if (v.ViewType == ViewType.ThreeD
                    || v.ViewType == ViewType.FloorPlan
                    || v.ViewType == ViewType.CeilingPlan
                    || v.ViewType == ViewType.DrawingSheet)
                {
                    ids.Add(v.Id);
                }
            }
            return ids;
        }

        private static bool IsFreshNonEmpty(string path, DateTime minWriteUtc)
        {
            if (!File.Exists(path)) return false;
            try
            {
                FileInfo fi = new FileInfo(path);
                return fi.Length > 0 && fi.LastWriteTimeUtc >= minWriteUtc;
            }
            catch
            {
                return false;
            }
        }

        private static string VerifyOutput(
            string outDir, string baseName, string ext, DateTime minWriteUtc)
        {
            string dotExt = "." + ext.TrimStart('.').ToLowerInvariant();
            string target = Path.Combine(outDir, baseName + dotExt);
            string doubled = Path.Combine(outDir, baseName + dotExt + dotExt);
            string bare = Path.Combine(outDir, baseName);
            if (!IsFreshNonEmpty(target, minWriteUtc) && IsFreshNonEmpty(doubled, minWriteUtc))
            {
                try
                {
                    if (File.Exists(target)) File.Delete(target);
                    File.Move(doubled, target);
                }
                catch { target = doubled; }
            }
            else if (!IsFreshNonEmpty(target, minWriteUtc) && IsFreshNonEmpty(bare, minWriteUtc))
            {
                try
                {
                    if (File.Exists(target)) File.Delete(target);
                    File.Move(bare, target);
                }
                catch { target = bare; }
            }
            if (IsFreshNonEmpty(target, minWriteUtc))
            {
                return target;
            }
            string bestPath = "";
            DateTime bestUtc = DateTime.MinValue;
            foreach (string f in Directory.GetFiles(outDir, "*" + dotExt))
            {
                string fname = Path.GetFileName(f);
                if (!fname.StartsWith(baseName, StringComparison.OrdinalIgnoreCase)) continue;
                if (!IsFreshNonEmpty(f, minWriteUtc)) continue;
                DateTime wt = new FileInfo(f).LastWriteTimeUtc;
                if (wt >= bestUtc)
                {
                    bestUtc = wt;
                    bestPath = f;
                }
            }
            return bestPath;
        }

        private static void OnDialogShowing(object sender, DialogBoxShowingEventArgs e)
        {
            try { e.OverrideResult(1); } catch { }
        }

        private static void OnFailuresProcessing(object sender, FailuresProcessingEventArgs e)
        {
            try
            {
                FailuresAccessor fa = e.GetFailuresAccessor();
                if (fa == null) return;
                bool resolvedAny = false;
                bool unresolvedError = false;
                foreach (FailureMessageAccessor fma in fa.GetFailureMessages())
                {
                    try
                    {
                        if (fma.GetSeverity() == FailureSeverity.Warning)
                        {
                            fa.DeleteWarning(fma);
                        }
                        else if (fma.HasResolutions() && fa.IsFailureResolutionPermitted(fma))
                        {
                            fa.ResolveFailure(fma);
                            resolvedAny = true;
                        }
                        else
                        {
                            unresolvedError = true;
                        }
                    }
                    catch
                    {
                        unresolvedError = true;
                    }
                }
                if (unresolvedError && fa.CanRollBackPendingTransaction())
                {
                    try
                    {
                        FailureHandlingOptions fho = fa.GetFailureHandlingOptions();
                        fho.SetClearAfterRollback(true);
                        fa.SetFailureHandlingOptions(fho);
                    }
                    catch { }
                    e.SetProcessingResult(FailureProcessingResult.ProceedWithRollBack);
                }
                else
                {
                    e.SetProcessingResult(
                        resolvedAny
                            ? FailureProcessingResult.ProceedWithCommit
                            : FailureProcessingResult.Continue);
                }
            }
            catch { }
        }

        private bool _armed = false;
        private string _armedCfgPath = "";

        private static string ResolveMatchingJobCfg()
        {
            string envCfg = Environment.GetEnvironmentVariable("GEMCAD_REVIT_ADDIN_CFG") ?? "";
            if (string.IsNullOrWhiteSpace(envCfg)) return "";
            string dllDir = Path.GetDirectoryName(typeof(BatchExportApp).Assembly.Location) ?? "";
            if (string.IsNullOrEmpty(dllDir)) return "";
            string expectedCfg = Path.Combine(dllDir, "gemcad_bim_export_job.cfg");
            try
            {
                string normEnv = Path.GetFullPath(envCfg.Trim());
                string normExpected = Path.GetFullPath(expectedCfg);
                if (!string.Equals(normEnv, normExpected, StringComparison.OrdinalIgnoreCase))
                {
                    return "";
                }
            }
            catch
            {
                return "";
            }
            return File.Exists(expectedCfg) ? expectedCfg : "";
        }

        public Result OnStartup(UIControlledApplication application)
        {
            string cfgPath = ResolveMatchingJobCfg();
            if (string.IsNullOrEmpty(cfgPath))
            {
                return Result.Succeeded;
            }
            _armedCfgPath = cfgPath;
            _armed = true;
            application.DialogBoxShowing += OnDialogShowing;
            application.ControlledApplication.FailuresProcessing += OnFailuresProcessing;
            application.ControlledApplication.ApplicationInitialized += OnApplicationInitialized;
            return Result.Succeeded;
        }

        public Result OnShutdown(UIControlledApplication application)
        {
            if (!_armed) return Result.Succeeded;
            try
            {
                application.DialogBoxShowing -= OnDialogShowing;
                application.ControlledApplication.FailuresProcessing -= OnFailuresProcessing;
                application.ControlledApplication.ApplicationInitialized -= OnApplicationInitialized;
            }
            catch { }
            return Result.Succeeded;
        }

        private void OnApplicationInitialized(object sender, ApplicationInitializedEventArgs e)
        {
            if (!_armed || string.IsNullOrEmpty(_armedCfgPath) || !File.Exists(_armedCfgPath)) return;
            string dllDir = Path.GetDirectoryName(typeof(BatchExportApp).Assembly.Location) ?? "";
            string cfgPath = _armedCfgPath;

            string inputPath = "";
            string outDir = "";
            string baseName = "";
            string fmt = "ifc";
            string ifcVer = "IFC4";
            string resultPath = Path.Combine(
                string.IsNullOrEmpty(dllDir) ? Path.GetTempPath() : dllDir,
                "gemcad_bim_export_result.json");

            Application app = sender as Application;
            Document doc = null;
            try
            {
                var cfg = ReadJobConfig(cfgPath);
                cfg.TryGetValue("InputPath", out inputPath);
                cfg.TryGetValue("OutputDir", out outDir);
                cfg.TryGetValue("OutputBaseName", out baseName);
                cfg.TryGetValue("ExportFormat", out fmt);
                cfg.TryGetValue("IfcVersion", out ifcVer);
                string cfgResultPath = "";
                if (cfg.TryGetValue("ResultJsonPath", out cfgResultPath) && !string.IsNullOrEmpty(cfgResultPath))
                {
                    resultPath = cfgResultPath;
                }
                else if (!string.IsNullOrEmpty(outDir))
                {
                    resultPath = Path.Combine(outDir, "gemcad_bim_export_result.json");
                }
                fmt = (fmt ?? "ifc").Trim().ToLowerInvariant();

                if (app == null)
                {
                    throw new InvalidOperationException("Revit Application handle unavailable.");
                }
                if (string.IsNullOrEmpty(outDir))
                {
                    throw new InvalidOperationException("Missing OutputDir in job config.");
                }
                Directory.CreateDirectory(outDir);
                bool isWorkshared = false;
                bool knownWorkshared = false;
                try
                {
                    BasicFileInfo bfi = BasicFileInfo.Extract(inputPath);
                    isWorkshared = bfi != null && bfi.IsWorkshared;
                    knownWorkshared = true;
                }
                catch
                {
                    knownWorkshared = false;
                }
                if (knownWorkshared && !isWorkshared)
                {
                    doc = app.OpenDocumentFile(inputPath);
                }
                else
                {
                    ModelPath mp = ModelPathUtils.ConvertUserVisiblePathToModelPath(inputPath);
                    OpenOptions openOpts = new OpenOptions();
                    openOpts.DetachFromCentralOption =
                        DetachFromCentralOption.DetachAndPreserveWorksets;
                    doc = app.OpenDocumentFile(mp, openOpts);
                }

                DateTime minWriteUtc = DateTime.UtcNow.AddSeconds(-2);
                bool exported = false;
                if (fmt == "ifc")
                {
                    IFCExportOptions opts = new IFCExportOptions();
                    opts.FileVersion = ParseIfcVersion(ifcVer);
                    opts.ExportBaseQuantities = true;
                    opts.AddOption("SpaceBoundaryLevel", "1");
                    using (Transaction tx = new Transaction(doc, "GemCAD Export IFC"))
                    {
                        tx.Start();
                        exported = doc.Export(outDir, baseName + ".ifc", opts);
                        tx.RollBack();
                    }
                }
                else if (fmt == "dwg")
                {
                    DWGExportOptions opts = new DWGExportOptions();
                    opts.FileVersion = ACADVersion.R2018;
                    opts.MergedViews = true;
                    ICollection<ElementId> views = CollectViews(doc);
                    if (views.Count == 0)
                    {
                        throw new InvalidOperationException("No printable 3D/plan/sheet views found for DWG export.");
                    }
                    exported = doc.Export(outDir, baseName, views, opts);
                }
                else if (fmt == "dxf")
                {
                    DXFExportOptions opts = new DXFExportOptions();
                    opts.FileVersion = ACADVersion.R2018;
                    ICollection<ElementId> views = CollectViews(doc);
                    if (views.Count == 0)
                    {
                        throw new InvalidOperationException("No printable 3D/plan/sheet views found for DXF export.");
                    }
                    exported = doc.Export(outDir, baseName, views, opts);
                }
                else if (fmt == "nwc")
                {
                    NavisworksExportOptions opts = new NavisworksExportOptions();
                    opts.ExportScope = NavisworksExportScope.Model;
                    doc.Export(outDir, baseName + ".nwc", opts);
                    exported = true;
                }
                else
                {
                    throw new InvalidOperationException("Unsupported export format: " + fmt);
                }

                string verified = VerifyOutput(outDir, baseName, fmt, minWriteUtc);
                long sizeBytes = string.IsNullOrEmpty(verified) ? 0 : new FileInfo(verified).Length;
                bool ok = exported && !string.IsNullOrEmpty(verified) && sizeBytes > 0;
                WriteResult(
                    resultPath, ok, verified, sizeBytes, fmt,
                    fmt == "ifc" ? ifcVer : "",
                    app.VersionNumber ?? "",
                    ok ? "" : "Revit Export did not produce a non-empty file.");
            }
            catch (Exception ex)
            {
                WriteResult(
                    resultPath, false, "", 0, fmt,
                    fmt == "ifc" ? ifcVer : "",
                    app != null ? (app.VersionNumber ?? "") : "",
                    ex.ToString());
            }
            finally
            {
                if (doc != null)
                {
                    try { doc.Close(false); } catch { }
                }
                try
                {
                    if (app != null)
                    {
                        UIApplication uiApp = new UIApplication(app);
                        RevitCommandId exitId = RevitCommandId.LookupPostableCommandId(
                            PostableCommand.ExitRevit);
                        if (exitId != null) uiApp.PostCommand(exitId);
                    }
                }
                catch { }
            }
        }
    }
}
"""


def _extract_revit_year(revit_exe: str) -> int:
  """Extracts the 4-digit Revit release year from an installation path."""
  match = _REVIT_YEAR_RE.search(revit_exe or "")
  if match:
    try:
      return int(match.group(1))
    except ValueError:
      return 0
  return 0


def _discover_revit_exes() -> list[str]:
  """Finds installed `Revit.exe` paths sorted newest release first."""
  found: list[str] = []
  for drv in ("C:", "D:"):
    pat = os.path.join(
        drv + "\\", "Program Files", "Autodesk", "Revit *", "Revit.exe"
    )
    found.extend(glob.glob(pat))
  unique = sorted(
      set(found),
      key=lambda p: (_extract_revit_year(p), p.lower()),
      reverse=True,
  )
  return unique


def _discover_navisworks_installs() -> dict[str, Any]:
  """Discovers Navisworks `FileToolsTaskRunner.exe` and `Roamer.exe` paths."""
  runners: list[str] = []
  roamers: list[str] = []
  for drv in ("C:", "D:"):
    base = os.path.join(drv + "\\", "Program Files", "Autodesk", "Navisworks *")
    runners.extend(glob.glob(os.path.join(base, "FileToolsTaskRunner.exe")))
    roamers.extend(glob.glob(os.path.join(base, "Roamer.exe")))
  runners_sorted = sorted(set(runners), reverse=True)
  roamers_sorted = sorted(set(roamers), reverse=True)
  # Prefer Manage / Simulate over Freedom viewer-only installs.
  manage_or_sim_runners = [
      p for p in runners_sorted if "freedom" not in p.lower()
  ]
  manage_or_sim_roamers = [
      p for p in roamers_sorted if "freedom" not in p.lower()
  ]
  selected_runner = manage_or_sim_runners[0] if manage_or_sim_runners else ""
  selected_roamer = (
      manage_or_sim_roamers[0]
      if manage_or_sim_roamers
      else (roamers_sorted[0] if roamers_sorted else "")
  )
  freedom_only = bool(
      not selected_runner
      and selected_roamer
      and "freedom" in selected_roamer.lower()
  )
  return {
      "runner_exe": selected_runner,
      "roamer_exe": selected_roamer,
      "all_runners": runners_sorted,
      "all_roamers": roamers_sorted,
      "freedom_only": freedom_only,
  }


_NET_TFM_RE = re.compile(r"^net(\d+)\.(\d+)(?:-windows)?$", re.IGNORECASE)


def _detect_revit_dotnet_tfm(
    revit_exe: str, revit_year: int
) -> tuple[str, int]:
  """Detects the required .NET TargetFramework and major SDK for Revit 2025+."""
  revit_dir = os.path.dirname(revit_exe or "")
  if revit_dir:
    rt_cfg = os.path.join(revit_dir, "RevitAPI.runtimeconfig.json")
    if os.path.isfile(rt_cfg):
      try:
        parsed = json.loads(pathlib.Path(rt_cfg).read_text(encoding="utf-8"))
        rt_opts = (
            parsed.get("runtimeOptions") if isinstance(parsed, dict) else {}
        )
        if isinstance(rt_opts, dict):
          tfm_raw = str(rt_opts.get("tfm") or "").strip()
          match = _NET_TFM_RE.match(tfm_raw)
          if match:
            major = int(match.group(1))
            minor = int(match.group(2))
            return f"net{major}.{minor}-windows", major
      except (OSError, ValueError, TypeError):
        pass
  if revit_year >= 2027:
    return "net10.0-windows", 10
  return "net8.0-windows", 8


def _has_dotnet_sdk(dotnet_exe: str, min_major: int = 8) -> bool:
  """Returns True if `dotnet_exe` has an SDK with major version >= min_major."""
  try:
    chk = subprocess.run(
        [dotnet_exe, "--list-sdks"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        check=False,
        timeout=5,
    )
  except (OSError, subprocess.SubprocessError):
    return False
  if chk.returncode != 0:
    return False
  for line in (chk.stdout or "").splitlines():
    tok = line.strip().split(" ", 1)[0]
    major_str = tok.split(".", 1)[0]
    if major_str.isdigit() and int(major_str) >= min_major:
      return True
  return False


def _discover_revit_runners(
    revit_year: int, revit_exe: str = ""
) -> dict[str, str]:
  """Discovers installed Revit batch runners and C# compilers."""
  detected: dict[str, str] = {}
  local_app = os.environ.get("LOCALAPPDATA", "")
  program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
  windir = os.environ.get("WINDIR", r"C:\Windows")

  pyrevit_candidates = [
      shutil.which("pyrevit") or "",
      os.path.join(local_app, "pyRevit-Master", "bin", "pyrevit.exe")
      if local_app
      else "",
      r"C:\Program Files\pyRevit-Master\bin\pyrevit.exe",
      os.path.join(program_data, "pyRevit-Master", "bin", "pyrevit.exe"),
  ]
  for cand in pyrevit_candidates:
    if cand and os.path.isfile(cand):
      detected["pyrevit"] = cand
      break

  batch_rvt_candidates = [
      shutil.which("BatchRvt") or "",
      os.path.join(local_app, "RevitBatchProcessor", "BatchRvt.exe")
      if local_app
      else "",
      r"C:\Program Files\RevitBatchProcessor\BatchRvt.exe",
  ]
  for cand in batch_rvt_candidates:
    if cand and os.path.isfile(cand):
      detected["batch_rvt"] = cand
      break

  if revit_year >= 2025:
    _, req_major = _detect_revit_dotnet_tfm(revit_exe, revit_year)
    dotnet_candidates = [
        shutil.which("dotnet") or "",
        r"C:\Program Files\dotnet\dotnet.exe",
    ]
    for cand in dotnet_candidates:
      if (
          cand
          and os.path.isfile(cand)
          and _has_dotnet_sdk(cand, min_major=req_major)
      ):
        detected["dotnet"] = cand
        break
  else:
    csc_candidates = [
        os.path.join(
            windir, "Microsoft.NET", "Framework64", "v4.0.30319", "csc.exe"
        ),
        shutil.which("csc") or "",
    ]
    for cand in csc_candidates:
      if cand and os.path.isfile(cand):
        detected["csc"] = cand
        break

  return detected


def _compile_revit_addin(
    *,
    revit_exe: str,
    revit_year: int,
    runners: dict[str, str],
    run_dir: str,
    job_id: str = "",
) -> tuple[str, str]:
  """Compiles a job-scoped Revit export add-in DLL against local Revit APIs.

  Args:
    revit_exe: Path to the installed `Revit.exe` executable.
    revit_year: 4-digit Revit release year (e.g., 2024 or 2025).
    runners: Discovered runner/compiler paths keyed by tool name.
    run_dir: Working directory for intermediate sources and output DLL.
    job_id: Optional job identifier to isolate concurrent assembly names.

  Returns:
    Tuple of `(dll_path, error_message)`.
  """
  revit_dir = os.path.dirname(revit_exe)
  revit_api = os.path.join(revit_dir, "RevitAPI.dll")
  revit_api_ui = os.path.join(revit_dir, "RevitAPIUI.dll")
  if not (os.path.isfile(revit_api) and os.path.isfile(revit_api_ui)):
    return "", f"RevitAPI.dll/RevitAPIUI.dll not found in {revit_dir}."

  safe_job = _SAFE_ID_RE.sub("_", job_id or "")[:40]
  run_tag = hashlib.sha256(
      os.path.abspath(run_dir).encode("utf-8", errors="replace")
  ).hexdigest()[:8]
  asm_name = (
      f"GemCadRevitBatchExport_{safe_job}_{run_tag}"
      if safe_job
      else f"GemCadRevitBatchExport_{run_tag}"
  )
  cs_path = os.path.join(run_dir, "GemCadRevitBatchExport.cs")
  pathlib.Path(cs_path).write_text(
      _REVIT_CSHARP_COMMAND_SOURCE, encoding="utf-8"
  )
  dll_path = os.path.join(run_dir, f"{asm_name}.dll")

  if revit_year >= 2025:
    tfm, req_major = _detect_revit_dotnet_tfm(revit_exe, revit_year)
    dotnet_exe = runners.get("dotnet", "")
    if not dotnet_exe:
      return (
          "",
          (
              f"Revit {revit_year} ({tfm}) requires .NET {req_major}+ SDK"
              " (`dotnet`) to compile C# add-in."
          ),
      )
    csproj_path = os.path.join(run_dir, "GemCadRevitBatchExport.csproj")
    esc_run_dir = saxutils.escape(run_dir)
    esc_revit_api = saxutils.escape(revit_api)
    esc_revit_api_ui = saxutils.escape(revit_api_ui)
    csproj_xml = (
        '<Project Sdk="Microsoft.NET.Sdk">\n'
        "  <PropertyGroup>\n"
        f"    <TargetFramework>{saxutils.escape(tfm)}</TargetFramework>\n"
        "    <UseWPF>true</UseWPF>\n"
        "    <PlatformTarget>x64</PlatformTarget>\n"
        f"    <AssemblyName>{saxutils.escape(asm_name)}</AssemblyName>\n"
        "    <OutputPath>"
        + esc_run_dir
        + "\\</OutputPath>\n"
        "    <AppendTargetFrameworkToOutputPath>false"
        "</AppendTargetFrameworkToOutputPath>\n"
        "    <CopyLocalLockFileAssemblies>false"
        "</CopyLocalLockFileAssemblies>\n"
        "    <EnableDefaultCompileItems>false</EnableDefaultCompileItems>\n"
        "    <NoWarn>MSB3277</NoWarn>\n"
        "  </PropertyGroup>\n"
        "  <ItemGroup>\n"
        '    <Compile Include="GemCadRevitBatchExport.cs" />\n'
        '    <Reference Include="RevitAPI">'
        "<HintPath>"
        + esc_revit_api
        + "</HintPath>"
        "<Private>false</Private></Reference>\n"
        '    <Reference Include="RevitAPIUI">'
        "<HintPath>"
        + esc_revit_api_ui
        + "</HintPath>"
        "<Private>false</Private></Reference>\n"
        "  </ItemGroup>\n"
        "</Project>\n"
    )
    pathlib.Path(csproj_path).write_text(csproj_xml, encoding="utf-8")
    try:
      proc = subprocess.run(
          [dotnet_exe, "build", csproj_path, "-c", "Release", "--nologo"],
          cwd=run_dir,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
          timeout=90,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      return "", f"Failed to run dotnet build for Revit C# add-in: {exc}"
  else:
    csc_exe = runners.get("csc", "")
    if not csc_exe:
      return "", "Windows .NET Framework `csc.exe` not found."
    try:
      proc = subprocess.run(
          [
              csc_exe,
              "/nologo",
              "/target:library",
              "/platform:x64",
              f"/out:{dll_path}",
              f"/reference:{revit_api}",
              f"/reference:{revit_api_ui}",
              cs_path,
          ],
          cwd=run_dir,
          stdin=subprocess.DEVNULL,
          capture_output=True,
          text=True,
          encoding="utf-8",
          errors="replace",
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
          check=False,
          timeout=60,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      return "", f"Failed to run csc.exe for Revit C# add-in: {exc}"

  if proc.returncode != 0 or not os.path.isfile(dll_path):
    err_detail = (proc.stderr or proc.stdout or "").strip()[-800:]
    return "", f"Failed to compile Revit C# export add-in: {err_detail}"
  return dll_path, ""


def _validate_path_no_ctrl(val: str, label: str = "path") -> str:
  """Rejects CR/LF/NUL control characters in filesystem paths or tokens."""
  text = val or ""
  if _UNSAFE_PATH_CTRL_RE.search(text):
    raise ValueError(f"Unsafe control/newline character in {label}: {text!r}")
  return text


def _build_revit_addin_manifest(
    dll_path: str,
    client_guid: str,
    command_name: str = "GemCAD Batch Export",
) -> str:
  """Returns XML contents of a scoped per-user Revit `.addin` manifest."""
  esc_dll = saxutils.escape(_validate_path_no_ctrl(dll_path, "dll_path"))
  esc_guid = saxutils.escape(_validate_path_no_ctrl(client_guid, "client_guid"))
  esc_name = saxutils.escape(
      _validate_path_no_ctrl(
          command_name or "GemCAD Batch Export", "command_name"
      )
  )
  return (
      '<?xml version="1.0" encoding="utf-8" standalone="no"?>\n'
      "<RevitAddIns>\n"
      '  <AddIn Type="Application">\n'
      "    <Name>"
      + esc_name
      + "</Name>\n    <Assembly>"
      + esc_dll
      + "</Assembly>\n    <AddInId>"
      + esc_guid
      + "</AddInId>\n"
      "    <FullClassName>GemCadRevitBatch.BatchExportApp</FullClassName>\n"
      "    <VendorId>GEMC</VendorId>\n"
      "    <VendorDescription>GemCAD</VendorDescription>\n"
      "  </AddIn>\n"
      "</RevitAddIns>\n"
  )


def _escape_journal_str(val: str) -> str:
  """Escapes quotes for Revit VBScript journal string literals."""
  clean = _validate_path_no_ctrl(val or "", "journal literal")
  return clean.replace('"', '""')


def _build_revit_job_cfg(
    *,
    input_path: str,
    output_dir: str,
    output_base_name: str,
    export_format: str,
    ifc_version: str,
    result_json_path: str,
) -> str:
  """Builds a sibling UTF-8 key=value job config read by `BatchExportApp`."""
  pairs = [
      ("InputPath", _validate_path_no_ctrl(input_path, "input_path")),
      ("OutputDir", _validate_path_no_ctrl(output_dir, "output_dir")),
      (
          "OutputBaseName",
          _validate_path_no_ctrl(output_base_name, "output_base_name"),
      ),
      ("ExportFormat", _validate_path_no_ctrl(export_format, "export_format")),
      ("IfcVersion", _validate_path_no_ctrl(ifc_version, "ifc_version")),
      (
          "ResultJsonPath",
          _validate_path_no_ctrl(result_json_path, "result_json_path"),
      ),
  ]
  return "\n".join(f"{k}={v}" for k, v in pairs) + "\n"


def _build_revit_journal() -> str:
  """Builds a minimal Revit journal script that cleanly exits after startup."""
  lines = [
      "' GemCAD automated Revit batch export exit journal",
      "Dim Jrn",
      "Set Jrn = CrsJournalScript",
      (
          'Jrn.Command "SystemMenu" , "Quit the application; prompts to save'
          ' projects , ID_APP_EXIT"'
      ),
  ]
  return "\r\n".join(lines) + "\r\n"


def _clear_stale_run_outputs(run_dir: str) -> None:
  """Removes stale per-run result/exit files when a `job_id` is reused."""
  for fname in (
      _BIM_RESULT_FILENAME,
      "gemcad_exitcode.txt",
      "gemcad_stdout.log",
      "gemcad_stderr.log",
  ):
    stale = os.path.join(run_dir, fname)
    if os.path.isfile(stale):
      try:
        os.unlink(stale)
      except OSError:
        pass


if "terminate_win32_process_tree" not in globals():
  _pkg = globals().get("__package__")
  try:
    _win32_proc: Any = (
        importlib.import_module(".win32_process_enum", _pkg)
        if _pkg
        else importlib.import_module("win32_process_enum")
    )
    terminate_win32_process_tree = _win32_proc.terminate_win32_process_tree
  except ImportError:
    pass


def _terminate_win32_process_tree(pid_num: int) -> bool:
  """Walks and terminates creation-time-verified Windows descendants."""
  if pid_num <= 0 or os.name != "nt":
    return False
  term_fn: Any = globals().get("terminate_win32_process_tree")
  if not callable(term_fn):
    return False
  res = term_fn(pid_num, verify_exit=False, already_exited_stopped=True)
  return bool(res[0]) if res is not None else False


def _spawn_command(
    *,
    cmd: list[str],
    run_dir: str,
    async_mode: bool,
    timeout_s: float,
    env_overrides: dict[str, str] | None = None,
    cleanup_paths: list[str] | None = None,
) -> dict[str, Any]:
  """Runs a Windows command synchronously or spawns a detached Python runner."""
  stdout_log = os.path.join(run_dir, "gemcad_stdout.log")
  stderr_log = os.path.join(run_dir, "gemcad_stderr.log")
  exit_code_file = os.path.join(run_dir, "gemcad_exitcode.txt")
  _clear_stale_run_outputs(run_dir)

  for tok in cmd:
    _validate_path_no_ctrl(tok, "command argument")
  for path_to_clean in cleanup_paths or ():
    _validate_path_no_ctrl(path_to_clean, "cleanup path")

  if async_mode:
    runner_py = os.path.join(run_dir, "gemcad_launch_runner.py")
    spec_json = os.path.join(run_dir, "gemcad_launch_spec.json")
    pathlib.Path(runner_py).write_text(
        _DETACHED_PYTHON_RUNNER_TEMPLATE, encoding="utf-8"
    )
    pathlib.Path(spec_json).write_text(
        json.dumps(
            {
                "cmd": list(cmd),
                "run_dir": run_dir,
                "stdout_log": stdout_log,
                "stderr_log": stderr_log,
                "exit_code_file": exit_code_file,
                "env_overrides": dict(env_overrides or {}),
                "cleanup_paths": list(cleanup_paths or []),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    base_flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    # Windows OpenSSH assigns SSH exec sessions to a Job Object with
    # KILL_ON_JOB_CLOSE; break away so async exports survive SSH disconnect.
    breakaway_flag = getattr(
        subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0x01000000
    )
    spawn_flags = (
        (base_flags | breakaway_flag) if os.name == "nt" else base_flags
    )
    try:
      proc = subprocess.Popen(
          [sys.executable, runner_py, spec_json],
          cwd=run_dir,
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          creationflags=spawn_flags,
      )
    except OSError:
      if spawn_flags == base_flags:
        raise
      proc = subprocess.Popen(
          [sys.executable, runner_py, spec_json],
          cwd=run_dir,
          stdin=subprocess.DEVNULL,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
          creationflags=base_flags,
      )
    return {
        "async_started": True,
        "pid": int(proc.pid),
        "windows_started_epoch_s": time.time(),
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "exit_code_file": exit_code_file,
        "cleanup_paths": list(cleanup_paths or []),
        "command": cmd,
    }

  run_env = dict(os.environ)
  if env_overrides:
    run_env.update(env_overrides)
  t0 = time.monotonic()
  eff_timeout = max(5.0, float(timeout_s))
  proc: subprocess.Popen[Any] | None = None
  try:
    with open(stdout_log, "wb") as out_f, open(stderr_log, "wb") as err_f:
      proc = subprocess.Popen(
          cmd,
          cwd=run_dir,
          env=run_env,
          stdin=subprocess.DEVNULL,
          stdout=out_f,
          stderr=err_f,
          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
      )
      rc = int(proc.wait(timeout=eff_timeout))
    pathlib.Path(exit_code_file).write_text(str(rc), encoding="ascii")
    stdout_text = pathlib.Path(stdout_log).read_text(
        encoding="utf-8", errors="replace"
    )
    stderr_text = pathlib.Path(stderr_log).read_text(
        encoding="utf-8", errors="replace"
    )
    return {
        "async_started": False,
        "returncode": rc,
        "wall_time_s": round(time.monotonic() - t0, 3),
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "stdout_tail": stdout_text[-2000:],
        "stderr_tail": stderr_text[-1000:],
        "command": cmd,
    }
  except subprocess.TimeoutExpired as exc:
    if proc is not None and proc.poll() is None:
      tree_killed = False
      if os.name == "nt":
        try:
          tk = subprocess.run(
              ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
              stdin=subprocess.DEVNULL,
              capture_output=True,
              text=True,
              encoding="utf-8",
              errors="replace",
              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
              check=False,
              timeout=10,
          )
          tree_killed = tk.returncode == 0
        except (OSError, subprocess.SubprocessError):
          tree_killed = False
        if not tree_killed:
          _terminate_win32_process_tree(int(proc.pid))
      try:
        proc.kill()
      except OSError:
        pass
      try:
        proc.wait(timeout=5)
      except subprocess.TimeoutExpired:
        pass
    return {
        "async_started": False,
        "timed_out": True,
        "timeout_s": exc.timeout,
        "returncode": -1,
        "stdout_log": stdout_log,
        "stderr_log": stderr_log,
        "command": cmd,
        "error": f"BIM export command timed out after {exc.timeout}s.",
    }
  finally:
    for path_to_clean in cleanup_paths or ():
      if path_to_clean and os.path.isfile(path_to_clean):
        try:
          os.unlink(path_to_clean)
        except OSError:
          pass


def _resolve_output_target(
    *,
    input_path: str,
    output_path: str,
    export_format: str,
    run_dir: str,
) -> tuple[str, str]:
  """Resolves `(output_dir, output_base_name)` for the requested export."""
  dot_ext = "." + export_format.lstrip(".").lower()
  stem = pathlib.Path(input_path).stem or "model"
  cleaned_out = (output_path or "").strip()
  if not cleaned_out:
    out_dir = os.path.join(run_dir, "out")
    os.makedirs(out_dir, exist_ok=True)
    return out_dir, stem
  if cleaned_out.lower().endswith(dot_ext):
    out_dir = os.path.dirname(cleaned_out) or run_dir
    base_name = pathlib.Path(cleaned_out).stem or stem
  else:
    out_dir = cleaned_out
    base_name = stem
  os.makedirs(out_dir, exist_ok=True)
  return out_dir, base_name


def _run_navisworks_export(
    *,
    input_path: str,
    export_format: str,
    output_path: str,
    run_dir: str,
    async_mode: bool,
    timeout_s: float,
) -> dict[str, Any]:
  """Executes real Navisworks Manage/Simulate batch export."""
  nav = _discover_navisworks_installs()
  roamer_exe = str(nav.get("roamer_exe") or "")
  runner_exe = str(nav.get("runner_exe") or "")
  if nav.get("freedom_only"):
    return {
        "status": "unavailable",
        "backend": "navisworks",
        "windows_navisworks_exe": roamer_exe,
        "navisworks_edition": "freedom_viewer_only",
        "requested_export_format": export_format,
        "error": (
            "Only Navisworks Freedom (read-only viewer) was found on this"
            " Windows host; batch export requires Navisworks Manage or"
            " Simulate."
        ),
    }
  if not runner_exe:
    return {
        "status": "unavailable",
        "backend": "navisworks",
        "windows_navisworks_exe": roamer_exe,
        "requested_export_format": export_format,
        "error": (
            "Autodesk Navisworks Manage/Simulate FileToolsTaskRunner.exe was"
            " not found on this Windows host."
        ),
    }
  if export_format != "nwd":
    return {
        "status": "error",
        "backend": "navisworks",
        "windows_navisworks_exe": runner_exe,
        "requested_export_format": export_format,
        "error": (
            "Navisworks FileToolsTaskRunner exports 'nwd' only, not"
            f" {export_format!r}. Use Revit for IFC/DWG/DXF/NWC export or APS"
            " for IFC/DWG/OBJ/STEP/STL."
        ),
    }

  out_dir, base_name = _resolve_output_target(
      input_path=input_path,
      output_path=output_path,
      export_format=export_format,
      run_dir=run_dir,
  )
  expected_out = os.path.join(out_dir, f"{base_name}.{export_format}")
  norm_input = os.path.normcase(os.path.abspath(input_path))
  if os.path.normcase(os.path.abspath(expected_out)) == norm_input:
    return {
        "status": "error",
        "backend": "navisworks",
        "runner_used": "file_tools_task_runner",
        "solver_exe": runner_exe,
        "windows_navisworks_exe": runner_exe,
        "run_dir": run_dir,
        "output_dir": out_dir,
        "expected_output_path": expected_out,
        "requested_export_format": export_format,
        "error": (
            "Refusing to overwrite input Navisworks model in place:"
            f" {expected_out!r}. Specify a different `output_path`."
        ),
    }
  input_list_path = os.path.join(run_dir, "input_list.txt")
  pathlib.Path(input_list_path).write_text(
      input_path + "\r\n", encoding="utf-8"
  )
  batch_log = os.path.join(run_dir, "navisworks_batch.log")
  cmd = [
      runner_exe,
      "/i",
      input_list_path,
      "/of",
      expected_out,
      "/over",
      "/log",
      batch_log,
  ]

  preflight = _check_bim_license_preflight("navisworks")
  if not preflight.get("ok", True):
    return {
        **preflight,
        "backend": "navisworks",
        "runner_used": "file_tools_task_runner",
        "solver_exe": runner_exe,
        "windows_navisworks_exe": runner_exe,
        "run_dir": run_dir,
        "requested_export_format": export_format,
    }

  spawn_min_mtime = time.time() - 2.0
  exec_res = _spawn_command(
      cmd=cmd,
      run_dir=run_dir,
      async_mode=async_mode,
      timeout_s=timeout_s,
  )
  base_payload: dict[str, Any] = {
      "backend": "navisworks",
      "runner_used": "file_tools_task_runner",
      "solver_exe": runner_exe,
      "windows_navisworks_exe": runner_exe,
      "run_dir": run_dir,
      "output_dir": out_dir,
      "output_base_name": base_name,
      "resolved_input_path": input_path,
      "expected_output_path": expected_out,
      "output_log": batch_log,
      "requested_export_format": export_format,
      **exec_res,
  }
  if async_mode:
    base_payload["status"] = "running"
    return base_payload

  if exec_res.get("timed_out"):
    base_payload["status"] = "error"
    return base_payload

  def _is_valid_nav_out(cand: str) -> bool:
    if not cand or not os.path.isfile(cand):
      return False
    if os.path.normcase(os.path.abspath(cand)) == norm_input:
      return False
    try:
      return (
          os.path.getsize(cand) > 0
          and os.path.getmtime(cand) >= spawn_min_mtime
      )
    except OSError:
      return False

  verified_out = expected_out if _is_valid_nav_out(expected_out) else ""
  if not verified_out:
    base_prefix = base_name.lower()
    cands = [
        p
        for p in glob.glob(
            os.path.join(glob.escape(out_dir), f"*.{export_format}")
        )
        if os.path.basename(p).lower().startswith(base_prefix)
        and _is_valid_nav_out(p)
    ]
    cands.sort(key=os.path.getmtime, reverse=True)
    verified_out = cands[0] if cands else ""
  size_bytes = os.path.getsize(verified_out) if verified_out else 0
  ok = (
      int(exec_res.get("returncode", -1)) == 0
      and bool(verified_out)
      and size_bytes > 0
  )
  log_tail = ""
  if os.path.isfile(batch_log):
    try:
      log_tail = "\n".join(
          pathlib.Path(batch_log)
          .read_text(encoding="utf-8", errors="replace")
          .splitlines()[-120:]
      )
    except OSError:
      log_tail = ""
  base_payload.update({
      "status": "ok" if ok else "error",
      "output_path": verified_out,
      "size_bytes": int(size_bytes),
      "log_tail": log_tail,
  })
  if not ok and not base_payload.get("error"):
    base_payload["error"] = (
        "Navisworks FileToolsTaskRunner exited with code"
        f" {exec_res.get('returncode')} without producing a non-empty"
        f" .{export_format} file."
    )
  return base_payload


def _run_revit_export(
    *,
    input_path: str,
    export_format: str,
    ifc_version: str,
    output_path: str,
    run_dir: str,
    job_id: str,
    async_mode: bool,
    timeout_s: float,
) -> dict[str, Any]:
  """Executes real Autodesk Revit batch export via pyRevit, BatchRvt, or C#."""
  revit_exes = _discover_revit_exes()
  revit_exe = revit_exes[0] if revit_exes else ""
  if not revit_exe:
    return {
        "status": "unavailable",
        "backend": "revit",
        "windows_revit_exe": "",
        "requested_export_format": export_format,
        "error": "Autodesk Revit.exe was not found on this Windows host.",
    }
  if export_format not in ("ifc", "dwg", "dxf", "nwc"):
    return {
        "status": "error",
        "backend": "revit",
        "windows_revit_exe": revit_exe,
        "requested_export_format": export_format,
        "error": (
            "Revit batch export supports 'ifc', 'dwg', 'dxf', and 'nwc', not"
            f" {export_format!r}."
        ),
    }

  revit_year = _extract_revit_year(revit_exe)
  out_dir, base_name = _resolve_output_target(
      input_path=input_path,
      output_path=output_path,
      export_format=export_format,
      run_dir=run_dir,
  )
  result_json_path = os.path.join(run_dir, _BIM_RESULT_FILENAME)
  job_cfg_path = os.path.join(run_dir, "job_config.json")
  pathlib.Path(job_cfg_path).write_text(
      json.dumps(
          {
              "input_path": input_path,
              "output_dir": out_dir,
              "output_base_name": base_name,
              "export_format": export_format,
              "ifc_version": ifc_version,
              "result_json_path": result_json_path,
          },
          indent=2,
      ),
      encoding="utf-8",
  )
  script_path = os.path.join(run_dir, "gemcad_revit_export.py")
  pathlib.Path(script_path).write_text(
      _REVIT_PYTHON_EXPORTER_TEMPLATE, encoding="utf-8"
  )

  runners = _discover_revit_runners(revit_year, revit_exe=revit_exe)
  cmd: list[str] = []
  runner_used = ""
  env_overrides: dict[str, str] = {"GEMCAD_REVIT_JOB_JSON": job_cfg_path}
  cleanup_paths: list[str] = []
  compile_err = ""

  if "pyrevit" in runners:
    runner_used = "pyrevit"
    cmd = [runners["pyrevit"], "run", script_path, input_path]
    if revit_year > 0:
      cmd.append(f"--revit={revit_year}")
    cmd.append("--purge")
  elif "batch_rvt" in runners:
    runner_used = "batch_rvt"
    model_list = os.path.join(run_dir, "rvt_models.txt")
    pathlib.Path(model_list).write_text(input_path + "\r\n", encoding="utf-8")
    settings_path = os.path.join(run_dir, "batch_rvt_settings.json")
    pathlib.Path(settings_path).write_text(
        json.dumps(
            {
                "taskScriptFilePath": script_path,
                "revitFileListFilePath": model_list,
                "revitProcessingOption": "BatchRevitFileProcessing",
                "centralFileOpenOption": "Detach",
                "deleteLocalAfter": True,
                "discardWorksetsOnDetach": False,
                "timeoutThreshold": max(5, int(timeout_s // 60) + 1),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    cmd = [runners["batch_rvt"], "--settings_file", settings_path]
  else:
    dll_path, compile_err = _compile_revit_addin(
        revit_exe=revit_exe,
        revit_year=revit_year,
        runners=runners,
        run_dir=run_dir,
        job_id=job_id,
    )
    if dll_path:
      runner_used = "revit_journal_addin"
      appdata = os.environ.get("APPDATA", "")
      if not appdata or revit_year <= 0:
        return {
            "status": "unavailable",
            "backend": "revit",
            "windows_revit_exe": revit_exe,
            "revit_year": revit_year,
            "ready_script_path": script_path,
            "error": (
                "Cannot determine %APPDATA% or Revit release year for scoped"
                " .addin registration."
            ),
        }
      addins_dir = os.path.join(
          appdata, "Autodesk", "Revit", "Addins", str(revit_year)
      )
      os.makedirs(addins_dir, exist_ok=True)
      dll_stem = pathlib.Path(dll_path).stem
      addin_path = os.path.join(addins_dir, f"{dll_stem}.addin")
      client_guid = str(uuid.uuid4())
      command_name = f"GemCAD Batch Export {job_id}"
      pathlib.Path(addin_path).write_text(
          _build_revit_addin_manifest(
              dll_path, client_guid, command_name=command_name
          ),
          encoding="utf-8",
      )
      cleanup_paths.append(addin_path)
      try:
        addin_cfg_path = os.path.join(run_dir, _REVIT_JOB_CFG_FILENAME)
        pathlib.Path(addin_cfg_path).write_text(
            _build_revit_job_cfg(
                input_path=input_path,
                output_dir=out_dir,
                output_base_name=base_name,
                export_format=export_format,
                ifc_version=ifc_version,
                result_json_path=result_json_path,
            ),
            encoding="utf-8",
        )
        env_overrides["GEMCAD_REVIT_ADDIN_CFG"] = addin_cfg_path
        journal_path = os.path.join(run_dir, "gemcad_export_journal.txt")
        pathlib.Path(journal_path).write_bytes(
            _build_revit_journal().encode("utf-8")
        )
      except Exception:
        if os.path.isfile(addin_path):
          try:
            os.unlink(addin_path)
          except OSError:
            pass
        raise
      cmd = [revit_exe, journal_path]

  if not cmd:
    return {
        "status": "unavailable",
        "backend": "revit",
        "windows_revit_exe": revit_exe,
        "revit_year": revit_year,
        "detected_runners": sorted(runners.keys()),
        "ready_script_path": script_path,
        "requested_export_format": export_format,
        "error": (
            compile_err
            or (
                f"Autodesk Revit {revit_year or ''} was found at {revit_exe},"
                " but no automated runner (`pyrevit`, `BatchRvt.exe`, or"
                " matching C# compiler) is installed. Install pyRevit CLI"
                " (recommended) or .NET 8 SDK for Revit 2025+, or run the"
                f" generated script at `{script_path}`."
            )
        ),
    }

  preflight = _check_bim_license_preflight("revit")
  if not preflight.get("ok", True):
    for path_to_clean in cleanup_paths:
      if path_to_clean and os.path.isfile(path_to_clean):
        try:
          os.unlink(path_to_clean)
        except OSError:
          pass
    return {
        **preflight,
        "backend": "revit",
        "runner_used": runner_used,
        "solver_exe": revit_exe,
        "windows_revit_exe": revit_exe,
        "revit_year": revit_year,
        "run_dir": run_dir,
        "requested_export_format": export_format,
    }

  try:
    exec_res = _spawn_command(
        cmd=cmd,
        run_dir=run_dir,
        async_mode=async_mode,
        timeout_s=timeout_s,
        env_overrides=env_overrides,
        cleanup_paths=cleanup_paths,
    )
  except Exception:
    for path_to_clean in cleanup_paths:
      if path_to_clean and os.path.isfile(path_to_clean):
        try:
          os.unlink(path_to_clean)
        except OSError:
          pass
    raise
  payload: dict[str, Any] = {
      "backend": "revit",
      "runner_used": runner_used,
      "solver_exe": revit_exe,
      "windows_revit_exe": revit_exe,
      "revit_year": revit_year,
      "run_dir": run_dir,
      "output_dir": out_dir,
      "output_base_name": base_name,
      "resolved_input_path": input_path,
      "expected_output_path": os.path.join(
          out_dir, f"{base_name}.{export_format}"
      ),
      "result_json_path": result_json_path,
      "output_log": result_json_path,
      "requested_export_format": export_format,
      "ifc_version": ifc_version if export_format == "ifc" else "",
      **exec_res,
  }
  if async_mode:
    payload["status"] = "running"
    return payload

  if exec_res.get("timed_out"):
    payload["status"] = "error"
    return payload

  result_data: dict[str, Any] = {}
  if os.path.isfile(result_json_path):
    try:
      loaded = json.loads(
          pathlib.Path(result_json_path).read_text(encoding="utf-8")
      )
      if isinstance(loaded, dict):
        result_data = loaded
    except (OSError, ValueError):
      result_data = {}

  out_file = str(result_data.get("output_path") or "")
  size_bytes = int(result_data.get("size_bytes") or 0)
  if out_file and os.path.isfile(out_file) and size_bytes <= 0:
    size_bytes = os.path.getsize(out_file)
  ok = bool(result_data.get("ok")) and bool(out_file) and size_bytes > 0
  payload.update({
      "status": "ok" if ok else "error",
      "output_path": out_file,
      "size_bytes": size_bytes,
      "revit_export_result": result_data,
  })
  if not ok:
    payload["error"] = str(
        result_data.get("error")
        or exec_res.get("error")
        or (
            f"Revit export runner ({runner_used}) finished with exit code"
            f" {exec_res.get('returncode')} without a verified"
            f" .{export_format} output file."
        )
    )
  return payload


def _is_reparse_or_symlink(path: str) -> bool:
  """Returns True if `path` is a symlink or Windows NTFS junction/reparse."""
  if not path:
    return False
  if os.path.islink(path):
    return True
  try:
    st = os.lstat(path)
    if getattr(st, "st_file_attributes", 0) & 0x400:
      return True
  except OSError:
    return False
  return False


def main(cfg: dict[str, Any]) -> None:
  """Executes a Windows Revit or Navisworks batch export and prints JSON."""
  marker = str(cfg.get("marker") or "")
  input_path = str(cfg.get("input_path") or "").strip()
  export_format = str(cfg.get("export_format") or "ifc").strip().lower()
  ifc_version = str(cfg.get("ifc_version") or "IFC4").strip()
  output_path = str(cfg.get("output_path") or "").strip()
  backend = str(cfg.get("backend") or "auto").strip().lower()
  async_mode = bool(cfg.get("async_mode", False))
  timeout_s = float(cfg.get("timeout_s") or 300.0)
  raw_job_id = str(cfg.get("job_id") or "")
  job_id = _SAFE_ID_RE.sub("_", raw_job_id)[:40] or f"bim_{int(time.time())}"
  run_dir_override = str(cfg.get("run_dir_override") or "").strip()
  raw_input_filename = str(cfg.get("input_filename") or "model.rvt").strip()

  if export_format not in _SUPPORTED_EXPORT_FORMATS:
    print(
        marker + json.dumps({
            "status": "error",
            "error": (
                f"Unsupported export_format {export_format!r}; expected one of"
                f" {sorted(_SUPPORTED_EXPORT_FORMATS)}."
            ),
        })
    )
    return

  if ifc_version not in _SUPPORTED_IFC_VERSIONS:
    ifc_version = "IFC4"

  try:
    _validate_path_no_ctrl(input_path, "input_path")
    _validate_path_no_ctrl(output_path, "output_path")
    _validate_path_no_ctrl(run_dir_override, "run_dir_override")
    _validate_path_no_ctrl(raw_input_filename, "input_filename")
  except ValueError as exc:
    print(marker + json.dumps({"status": "error", "error": str(exc)}))
    return

  if run_dir_override:
    if _is_reparse_or_symlink(run_dir_override):
      print(
          marker + json.dumps({
              "status": "error",
              "error": (
                  "Refusing symlink/junction run_dir_override:"
                  f" {run_dir_override!r}"
              ),
          })
      )
      return
    run_dir = run_dir_override
    os.makedirs(run_dir, mode=0o700, exist_ok=True)
  else:
    base_tmp = (
        os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir()
    )
    bim_root = os.path.join(base_tmp, "gemcad_bim")
    if _is_reparse_or_symlink(base_tmp) or _is_reparse_or_symlink(bim_root):
      print(
          marker + json.dumps({
              "status": "error",
              "error": f"Refusing symlink/junction temp root: {bim_root!r}",
          })
      )
      return
    os.makedirs(bim_root, mode=0o700, exist_ok=True)
    run_dir = os.path.join(bim_root, f"{job_id}_{secrets.token_hex(4)}")
    os.makedirs(run_dir, mode=0o700, exist_ok=False)
  _clear_stale_run_outputs(run_dir)

  input_b64 = str(cfg.get("input_b64") or "").strip()
  if input_b64 and not input_path:
    staged_name = os.path.basename(raw_input_filename)
    try:
      _validate_path_no_ctrl(staged_name, "staged_name")
    except ValueError as exc:
      print(marker + json.dumps({"status": "error", "error": str(exc)}))
      return
    staged_path = os.path.join(run_dir, staged_name or "model.rvt")
    pathlib.Path(staged_path).write_bytes(base64.b64decode(input_b64))
    input_path = staged_path

  if not input_path or not os.path.isfile(input_path):
    print(
        marker + json.dumps({
            "status": "error",
            "error": (
                f"Input BIM model not found on Windows host: {input_path!r}"
            ),
        })
    )
    return

  ext = pathlib.Path(input_path).suffix.lower()
  use_navisworks = backend == "navisworks" or (
      backend == "auto" and (ext in (".nwd", ".nwc") or export_format == "nwd")
  )
  if use_navisworks:
    out = _run_navisworks_export(
        input_path=input_path,
        export_format=export_format,
        output_path=output_path,
        run_dir=run_dir,
        async_mode=async_mode,
        timeout_s=timeout_s,
    )
  else:
    out = _run_revit_export(
        input_path=input_path,
        export_format=export_format,
        ifc_version=ifc_version,
        output_path=output_path,
        run_dir=run_dir,
        job_id=job_id,
        async_mode=async_mode,
        timeout_s=timeout_s,
    )
  out["job_id"] = job_id
  print(marker + json.dumps(out))
