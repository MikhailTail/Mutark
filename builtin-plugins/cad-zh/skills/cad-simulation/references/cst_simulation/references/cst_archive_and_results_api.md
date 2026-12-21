# CST Archive Format (`DE\x03\x04`), Results API & Design Studio Schematic Reference

--------------------------------------------------------------------------------

## 1. Archived `.cst` Binary Container Format & In-Memory Read-Only Parser

### Why `cst.results.ProjectFile` and `zipfile.ZipFile` Reject Archived `.cst` Files

When a CST project is saved in packed/archived mode (a standalone `.cst` file
without an unpacked `<project_name>/` sibling folder):

1.  `cst.results.ProjectFile(cst_path)` raises `UserWarning: Archived CST files
    are not supported. Please open the file in CST Studio Suite to unpack it`.
2.  Python's standard `zipfile.ZipFile(cst_path)` raises
    `BadZipFile: Bad magic number for central directory`.

**Root Cause**: CST modifies the standard PKZIP header signatures and widens the
MS-DOS 4-byte timestamp field to an 8-byte timestamp:

-   **Local File Header**: Starts with `b"DE\x03\x04"` (instead of `PK\x03\x04`)
    and is **34 bytes** fixed (instead of 30 bytes): `<4sHHHIIIIIHH` (`sig`,
    `ver`, `flags`, `comp`, `ts1`, `ts2`, `crc`, `csize`, `usize`, `fn_len`,
    `ex_len`).
-   **Central Directory Header**: Starts with `b"DE\x01\x02"` (instead of
    `PK\x01\x02`) and is **50 bytes** fixed (instead of 46 bytes):
    `<4sHHHHIIIIIHHHHHII` (`sig`, `ver_made`, `ver_ext`, `flags`, `comp`, `ts1`,
    `ts2`, `crc`, `csize`, `usize`, `fn_len`, `ex_len`, `cm_len`, `disk_start`,
    `int_attr`, `ext_attr`, `lh_off`).
-   **End of Central Directory (EOCD)**: Uses standard `b"PK\x05\x06"`
    (`<4sHHHHIIH`).
-   **Payload Compression**: `comp == 0` is stored raw; `comp == 8` is raw
    deflate (`zlib.decompress(raw_bytes, -15)`).

### Production In-Memory Read-Only `.cst` Parser

```python
import struct
import zlib


def read_cst_archive_in_memory(cst_path: str) -> dict[str, bytes]:
  """Reads all internal files of an archived .cst file in memory (zero disk writes)."""
  with open(cst_path, "rb") as f:
    data = f.read()
  eocd_pos = data.rfind(b"PK\x05\x06")
  if eocd_pos < 0:
    raise ValueError(f"EOCD signature PK\\x05\\x06 not found in {cst_path}")
  _, _, _, total_entries, cd_size, cd_offset, _ = struct.unpack(
      "<HHHHIIH", data[eocd_pos + 4 : eocd_pos + 22]
  )
  pos = cd_offset
  cd_end = cd_offset + cd_size
  entries: dict[str, bytes] = {}
  while pos < cd_end:
    sig = data[pos : pos + 4]
    if sig == b"DE\x01\x02":
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          _,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack("<HHHHIIIIIHHHHHII", data[pos + 4 : pos + 50])
      hdr_len = 50
    elif sig == b"PK\x01\x02":
      (
          _,
          _,
          _,
          comp,
          _,
          _,
          _,
          csize,
          _,
          fn_len,
          ex_len,
          cm_len,
          _,
          _,
          _,
          lh_off,
      ) = struct.unpack("<HHHHHHIIIHHHHHII", data[pos + 4 : pos + 46])
      hdr_len = 46
    else:
      break
    fname = data[pos + hdr_len : pos + hdr_len + fn_len].decode(
        "utf-8", errors="replace"
    )
    pos += hdr_len + fn_len + ex_len + cm_len

    lh_sig = data[lh_off : lh_off + 4]
    lh_len = 34 if lh_sig == b"DE\x03\x04" else 30
    l_fn_len, l_ex_len = struct.unpack(
        "<HH", data[lh_off + lh_len - 4 : lh_off + lh_len]
    )
    raw_start = lh_off + lh_len + l_fn_len + l_ex_len
    raw_bytes = data[raw_start : raw_start + csize]
    entries[fname] = (
        raw_bytes if comp == 0 else zlib.decompress(raw_bytes, -15)
    )
  return entries
```

--------------------------------------------------------------------------------

## 2. Internal Directory Anatomy of a CST Project

Relative Path                             | Purpose & Format
:---------------------------------------- | :---------------
`Model/Model.prj`                         | JSON project summary (`Last Problem Type`, `Last Solver Type`, `Mesh Cells`, `Mesh Type`, `ProjectVersion`).
`Model/Parameters.json`                   | JSON list of global parameters (`[{"name": "TC", "expr": "35", "value": "35"}]`).
`Model/simulationproperties.json`         | JSON solver configuration: `active_solver` (`"HF Time Domain"`), `frequency` (`minimum`, `maximum`, `unit`), and `solver_support` (`hpc_settings` for GPU/MPI/DC and `user acc settings`).
`Model/DCMC.json`                         | Distributed Computing / License server JSON (`{"port": 27000, "server": "..."}`).
`Model/3D/ModelHistory.json`              | Structured JSON array (`{"history": [{"caption": "...", "code": [...], "hidden": 0, "type": "vba"}]}`) containing every 3D modeling and setup step.
`Model/3D/Model.mod`                      | Plaintext VBA representation of the 3D history list (`'#Language "WWB-COM"`).
`Model/3D/2.cby` .. `N.cby` & `Model.ifm` | Binary ACIS (`ACIS BinaryFile`) B-Rep geometry streams imported by `With SAT .FileName "*N.cby" .Read`.
`Model/3D/anchorpoints.json`              | JSON array of `portpins` (`name`, 3D `position` $[x, y, z]$, and $3\times 3$ `rotation` matrix) and `anchorpoints`.
`Model/3D/Model.rpp` & `Model.gdc`        | Template-Based Post-Processing definitions (e.g., `Mix 3D Fields` reciprocity vector product `VecProd(e-field, h-field)`).
`ModelCache/Model.sab`                    | Compiled ACIS B-Rep solid assembly cache generated after history rebuild.
`Model/DS/schematic.xml`                  | Design Studio co-simulation schematic topology (`MWSSCHEM` 3D EM block, `TSFILE` Touchstone blocks, `EXTPORT` external ports, and `Link` nets).
`Model/DS/Block/<id>/*.sNp`               | Embedded Touchstone S-parameter files referenced by `TSFILE` blocks in Design Studio.

--------------------------------------------------------------------------------

## 3. Reading Simulation Results (`cst.results.ProjectFile`)

Once a project is unpacked (has an adjacent `<project_stem>/` directory
containing `Result/`), use `cst.results.ProjectFile` to query 0D/1D curves
without starting the GUI or checking out a solver license:

```python
import cst.results

pf = cst.results.ProjectFile(
    r"C:\Temp\MyProject.cst", allow_interactive=True
)
res3d = pf.get_3d()

# List all available result tree paths:
tree_items = res3d.get_tree_items()
s_param_items = [t for t in tree_items if t.startswith("1D Results\\S-Parameters\\")]

# Fetch complex S1,1 vs frequency:
s11_item = res3d.get_result_item(r"1D Results\S-Parameters\S1,1")
freqs_ghz = s11_item.get_xdata()
s11_complex = s11_item.get_ydata()
```

--------------------------------------------------------------------------------

## 4. Design Studio Schematic Co-Simulation (`Model/DS/schematic.xml`)

Design Studio (`prj.schematic`) links the 3D electromagnetic block
(`Class="MWSSCHEM"`) with multi-port Touchstone networks (`Class="TSFILE"`) and
external circuit ports (`Class="EXTPORT"`):

-   Each `<Block Id="1" Class="MWSSCHEM">` exposes `<Pin>` elements mapped to
    the active 3D ports (`<Port Name="1" Label="ANT1Corner"/>`, etc.).
-   Each `<Block Id="23" Class="TSFILE">` references a Touchstone file
    (`FileName="..."`) and exposes $N$ pins.
-   `<Block Class="EXTPORT">` defines external schematic ports (`1..K`).
-   `<Link>` elements connect pins between blocks and external ports via
    `<Pin Id="block_id" Port="port_idx" Type="Block"/>`.
-   You can execute Design Studio VBA commands via
    `prj.schematic.execute_vba_code(vba_str)` or update `Model/DS/schematic.xml`
    and `Model/DS/Block/` prior to saving the project.

--------------------------------------------------------------------------------

## 5. Community Open-Source CST Python Wrappers vs Native `cst.*` API

When searching GitHub for CST Studio Suite Python automation, several community
wrappers appear. In `cst-simulation`, **always use CST's bundled native
`cst.interface`, `cst.results`, and `cst.eda.pcb_api` libraries directly**
(Sections 1–4 above and `scripts/01_launch_session..07_archive/`), and treat
external wrappers according to their license and maturity tags:

-   `renanmav/pycst` (`https://github.com/renanmav/pycst`, Python, `Apache-2.0`,
    usage tag: `LEARN-LOGIC`): Lightweight COM / VBA macro string builder
    covering basic `Brick`, `Cylinder`, discrete port, and Touchstone export
    templates. Useful only for checking alternative VBA macro block strings; do
    not adopt its `win32com` session launcher (which lacks
    `DesignEnvironment(options=["--hide"])`, `set_quiet_mode(True)`, and
    `cst.eda.pcb_api`).
-   `temf/CST_Python_Interface` (`https://github.com/temf/CST_Python_Interface`,
    Python, no license / `None`, usage tag: `LINK-ONLY`): Unlicensed academic
    wrapper from TU Darmstadt TEMF. Keep as an external link only; do not read
    or copy its source code into this repository.

--------------------------------------------------------------------------------

## 6. Full 14-App Start Menu Registry, Parametric VBA Templates & Script Index

`list_apps` indexes all **14 CST Studio Suite Start Menu applications** (`11`
operable = `8` batch-capable + `3` GUI-only, plus `3` `admin_detect_only` L1
utilities) and `8` headless companion binaries (`Opera\code\bin\python.exe`,
`AMD64\idemmp_{dc,fitting,passivity,export,causality,checkaccuracy}.exe`,
`License Manager\lmutil.exe`), while permanently excluding
`Uninstall CST Studio Suite` (`EXCLUDED_DESTRUCTIVE_APP`):

<!-- mdformat off(keep compact GFM table rows) -->

| Slug & Start Menu Name | Binary / Startup Flag | Modes & Batch | Host Screen State & Operational Contract |
| :--- | :--- | :--- | :--- |
| `01_cst_studio_suite` — **CST Studio Suite** | `AMD64\CST DESIGN ENVIRONMENT_AMD64.exe` | `gui`, `headless` (`batch_capable=true`) | `main_window`; spawns `DBStorageServer_AMD64.exe` child; Python uses `set_quiet_mode(True)` (never `--hide`) |
| `02_idem` — **IdEM** | `-idem` / `AMD64\idemmp_*.exe` | `gui`, `headless` (`batch_capable=true`) | `main_window`; headless CLI exits with `rc` `0` or `1` on success (`-help`, never `-h`) |
| `03_idem_studio` — **IdEM Studio** | `-idemstudio` | `gui`, `headless` (`batch_capable=true`) | `main_window`; integrated macromodel workspace inside CST Design Environment |
| `04_antenna_magus` — **Antenna Magus** | `-antennamagus` (`AntennaMagusProfessional.exe`) | `gui` only (`batch_capable=false`) | `license_modal` when dedicated Antenna Magus seats are absent on FlexNet host |
| `05_fest3d` — **FEST3D** | `-fest3d` | `gui`, `headless` (`batch_capable=true`) | `license_modal` (`'No license for Fest3D found.'`) without dedicated `fest3d` seats |
| `06_opera` — **Opera** | `-opera` (`Opera\code\bin\operafea_manager.exe`) | `gui`, `headless` (`batch_capable=true`) | `main_window`; low-frequency EM, magnetics, and multiphysics FEA manager |
| `07_spark3d` — **SPARK3D** | `-spark3d` | `gui`, `headless` (`batch_capable=true`) | `license_modal` (`'No license for Spark3D found.'`) without dedicated `spark3d` seats |
| `08_wasp_net` — **WASP-NET** | `-waspnet` (`AMD64\WASP-NET\WaspNetGUI.exe`) | `gui` only (`batch_capable=false`) | `license_modal` (`'Unsupport license type'`) on FlexNet-only hosts because WASP-NET requires DSLS |
| `09_job_control_center` — **Job Control Center** | `AMD64\JobControl_AMD64.exe` | `gui` only (`batch_capable=false`) | `main_window`; local/distributed queue monitor (deduplicates `Distributed Computing` shortcut) |
| `10_cst_license_manager` — **CST License Manager** | `License Manager\CST License Manager.exe` / `lmutil.exe` | `gui`, `headless` (`batch_capable=true`) | `main_window`; GUI requires `__COMPAT_LAYER=RunAsInvoker` + `cwd=<install_root>\License Manager` |
| `11_cst_online_help` — **CST Online Help** | `Online Help\cst_studio_suite_help.htm` | `browser_launcher`, `headless` (`batch_capable=true`) | `main_window`; local HTML docs portal (prefer `search_cst_api` for agent lookups) |
| `12_cst_update_manager` — **CST Update Manager** | `AMD64\AutoUpdateGUI_AMD64.exe` | `detect_only` (`admin_detect_only=true`) | **L1 metadata only (`ADMIN_DETECT_ONLY`)** — never launched so installation patches are never altered |
| `13_dc_main_controller_admin` — **DC Main Controller Administration** | `AMD64\DC Main Controller\CSTDCMainControl_AMD64.exe` | `detect_only` (`admin_detect_only=true`) | **L1 metadata only (`ADMIN_DETECT_ONLY`)** — UAC service admin tool; never launched |
| `14_dc_solver_server_admin` — **DC Solver Server Administration** | `AMD64\DC Solver Server\CSTDCSolverControl_AMD64.exe` | `detect_only` (`admin_detect_only=true`) | **L1 metadata only (`ADMIN_DETECT_ONLY`)** — UAC solver service admin tool; never launched |

<!-- mdformat on -->

### 6.1 Complete Python `DesignEnvironment` + VBA History Snippet

Discover `<CST_ROOT>` dynamically via `CST_INSTALL_DIR`, `CST_STUDIO_DIR`, or
natural-sorted `C:\Program Files (x86)\CST Studio Suite*` /
`C:\Program Files\CST Studio Suite*`. Configure native DLL `PATH` and
`PYTHONPATH` **before** importing `cst.interface`:

```python
import os
import sys

cst_root = os.environ["CST_INSTALL_DIR"]  # discovered dynamically; never hardcode release years
os.environ["PATH"] = (
    rf"{cst_root}\AMD64;{cst_root}\Opera\code\bin;"
    rf"{cst_root}\Opera\code\bin\Library\bin;{cst_root}\License Manager;"
    + os.environ.get("PATH", "")
)
py_cst_lib = rf"{cst_root}\AMD64\python_cst_libraries"
if py_cst_lib not in sys.path:
  sys.path.insert(0, py_cst_lib)

import cst.interface

# Spawn isolated headless DesignEnvironment WITHOUT '--hide' (which hangs TCP IPC!)
de = cst.interface.DesignEnvironment.new()
de.set_quiet_mode(True)
proj = de.new_mws()

vba_setup_and_brick = """
StoreDoubleParameter "trace_w", "0.28"
StoreDoubleParameter "sub_h", "0.20"

With Units
  .Geometry "mm"
  .Frequency "GHz"
  .Time "ns"
End With

With Brick
  .Reset
  .Name "trace_line"
  .Component "component1"
  .Material "PEC"
  .Xrange "-trace_w/2", "trace_w/2"
  .Yrange "0", "5.0"
  .Zrange "0", "sub_h"
  .Create
End With

Pick.PickFaceFromId "component1:trace_line", "1"
Pick.NextPickToDatabase "1"
"""
proj.model3d.add_to_history("define parameters and trace brick", vba_setup_and_brick)
proj.save(r"C:\Temp\cst_job\microstrip.cst", include_results=False)
proj.close()
de.close()
```

-   **Parametric Database Picks**: When chaining geometry or port operations
    onto picked faces/edges, call `Pick.NextPickToDatabase "1"` before
    `Pick.PickFaceFromId` / `Pick.PickEdgeFromId` and reference picked
    coordinates via `"xp(1)"`, `"yp(1)"`, `"zp(1)"` so topological changes
    survive `Rebuild`. Use `StoreParameter` / `StoreDoubleParameter` /
    `MakeSureParameterExists` and read values via `RestoreDoubleParameter`.

### 6.2 Complete Local PBA Mesh, `DiscreteFacePort`, `LumpedFaceElement` & `Monitor` VBA Snippet

Wrap local mesh group overrides inside
`MeshSettings.AdjustItemMeshSettingsStart` / `AdjustItemMeshSettingsEnd` using
`With MeshSettings` -> `With .ItemMeshSettings ("group$<name>")`, and assign
solids using the `"solid$component:shape"` prefix:

```vb
With Mesh
  .MeshType "PBA"
  .SetCreator "High Frequency"
End With
With MeshSettings
  .SetMeshType "Hex"
  .StepsPerWaveNear "20"
  .StepsPerWaveFar "10"
End With

MeshSettings.AdjustItemMeshSettingsStart
Group.Add "meshgroup1", "mesh"
With MeshSettings
  With .ItemMeshSettings ("group$meshgroup1")
    .SetMeshType "Hex"
    .Set "dStepNear", "0.05", "0.05", "0.02"
    .Set "UseSameStepNearXYZ", 0
    .Set "VolumeRefinementStep", "0.05", "0.05", "0.02"
    .Set "VolumeRefinementType", "ABS_VALUE"
    .Set "Weight", 100
  End With
End With
Group.AddItem "solid$component1:trace_line", "meshgroup1"
MeshSettings.AdjustItemMeshSettingsEnd

Pick.PickEdgeFromId "component1:trace_line", "1", "1"
Pick.PickEdgeFromId "component1:gnd", "1", "1"
With DiscreteFacePort
  .Reset
  .PortNumber "1"
  .Type "SParameter"
  .Label "Port1"
  .Impedance "50.0"
  .SetP1 "True", "0.0", "0.0", "0.2"
  .SetP2 "True", "0.0", "0.0", "0.0"
  .CenterEdge "True"
  .Monitor "True"
  .Create
End With

Pick.PickEdgeFromId "component1:pad_a", "2", "2"
Pick.PickEdgeFromId "component1:pad_b", "4", "4"
With LumpedFaceElement
  .Reset
  .SetName "L_series1"
  .Folder "Folder1"
  .SetType "Inductor"
  .SetR "0.0"
  .SetL "1.5"
  .SetC "0.0"
  .SetP1 "True", "0.0", "5.0", "0.2"
  .SetP2 "True", "0.0", "5.0", "0.0"
  .Create
End With

With Monitor
  .Reset
  .Name "e-field (f=10)"
  .Dimension "Volume"
  .Domain "Frequency"
  .FieldType "Efield"
  .MonitorValue "10.0"
  .Create
End With

With Monitor
  .Reset
  .Name "h-field (f=10)"
  .Dimension "Volume"
  .Domain "Frequency"
  .FieldType "Hfield"
  .MonitorValue "10.0"
  .Create
End With
```

-   For 2D cutplane evaluation of 3D monitors, enable `Plot3DPlotsOn2DPlane`;
    preloaded `2D and 3D Field Results / - Mix 3D fields` templates live in
    `Model/3D/Model.rpp` & `Model.gdc` (evaluated via `EvaluateResultTemplates`,
    or mixed directly in post-processing VBA via `Result3D.Load` / `VectorProd`
    / `Save` / `AddToTree`; see Section 10.3 of
    `references/vba_geometry_and_setup_api.md`).

### 6.3 Automation & MCP Scripts Line-Count Reference

<!-- mdformat off(keep compact GFM table rows) -->

| Script Path | Lines | Role |
| :--- | :---: | :--- |
| `scripts/query_cst_api.py` (`query_cst_api.py`) + `scripts/cst_api_catalog.json.gz` (`cst_api_catalog.json.gz`) | 2781 | `< 0.2 s` offline CLI searcher over `13,392` Schema 1.3 CST APIs across 12 `--layer`, 9 `--solver`, and `--verified` filters |
| `scripts/setup_cst_mcp.py` (`setup_cst_mcp.py`) | 1041 | Pure-stdlib readiness checker (`--check`), optional `mcp` installer (`--install`), and ephemeral-safe MCP registrar (`--register-mcp`) |
| `scripts/mcp/launch_cst_simulation_mcp.py` (`launch_cst_simulation_mcp.py`) + `scripts/mcp/stdlib_mcp.py` (`stdlib_mcp.py`) | 109 / 459 | Dual-transport `FastMCP` / Day-0 zero-dependency JSON-RPC 2.0 stdio launcher (`PYTHONDONTWRITEBYTECODE=1`) |
| `scripts/mcp/server.py` (`server.py`) + `scripts/mcp/typed_tools.py` (`typed_tools.py`) + `scripts/mcp/templates/solvers_and_models.py` (`solvers_and_models.py`) | 917 / 2729 / 1645 | 30-tool `cst-simulation` MCP server (`16` core tools + `14` typed solver/PCB/IdEM tools and script/CLI templates) |
| `scripts/mcp/hosts.py` (`hosts.py`) + `scripts/mcp/jobs.py` (`jobs.py`) + `scripts/mcp/session.py` (`session.py`) | 2508 / 883 / 496 | Windows execution host router, `WM_CLOSE` modal handler, `.cst_mcp_token` job store, and read-only SHA-256 session manager |
| `scripts/mcp/script_guard.py` (`script_guard.py`) + `scripts/mcp/app_registry.py` (`app_registry.py`) + `scripts/mcp/knowledge.py` (`knowledge.py`) + `scripts/mcp/parsers.py` (`parsers.py`) + `scripts/mcp/typed_parsers.py` (`typed_parsers.py`) | 1467 / 498 / 749 / 860 / 1220 | `64 KB` VBA/Python/SPICE/CLI safety guard, 14-app registry, API/route index, and Touchstone/`.cst`/`.cir`/IdEM/typed parsers |
| `scripts/01_launch_session/cst_session_manager.py` (`cst_session_manager.py`) + `scripts/01_launch_session/cst_readonly_inspector.py` (`cst_readonly_inspector.py`) | 125 / 166 | Standalone Python `DesignEnvironment` session helper and license-free `DE\x03\x04` `.cst` archive inspector |
| `scripts/02_geometry/cst_geometry_builder.py` (`cst_geometry_builder.py`) + `scripts/02_geometry/cst_pcb_layout_builder.py` (`cst_pcb_layout_builder.py`) | 348 / 376 | Standalone 3D VBA history CAD builder and `cst.eda.pcb_api` multilayer PCB builder with CW void winding |
| `scripts/03_setup/cst_setup_configurator.py` (`cst_setup_configurator.py`) + `scripts/04_solve/cst_solver_runner.py` (`cst_solver_runner.py`) | 342 / 76 | Standalone PBA local mesh/port/monitor configurator and batch solver runner |
| `scripts/05_export/cst_result_exporter.py` (`cst_result_exporter.py`) + `scripts/06_capture/cst_view_capturer.py` (`cst_view_capturer.py`) + `scripts/07_archive/cst_project_archiver.py` (`cst_project_archiver.py`) | 54 / 63 / 124 | Standalone Touchstone / `cst.results` curve exporter, `Plot.RestoreView` PNG capturer, and `.cst` archiver |

<!-- mdformat on -->

### 6.4 Full `script_guard` Policy (`<= 64 KB`) & `doc-only` Branch Reference

Always preview mutating calls (`run_app_script`, `add_history_vba`,
`run_solver`, `build_pcb_layout`, `idem_*`) with `dry_run=True` before live
execution. `scripts/mcp/script_guard.py` (`script_guard.py`) enforces a
**`64 KB` (`65,536`-byte) payload cap** across `python`,
`vba`/`bas`/`mcs`/`saxbasic`, `spice`/`cir`, and `cli`:

-   **CST-Specific VBA & History Rules**:
    -   **Balanced `With ... End With`**: Every `With <Object>` statement (after
        stripping `'...` / `Rem` comments and string literals) must have a
        matching `End With` (`VBA_UNBALANCED_WITH`).
    -   **History-List Persistence**: Persistent 3D model, material, port, mesh,
        boundary, and solver edits must use `add_to_history` (`AddToHistory`);
        calling `execute_vba_code` / `ExecuteVBACode` or saving standalone
        `Sub Main` geometry edits without `AddToHistory` is blocked
        (`VBA_BYPASS_ADD_TO_HISTORY` / `PY_BYPASS_ADD_TO_HISTORY`), and
        `ClearHistory` / `DeleteHistory` / `HistoryList.Clear` are blocked
        (`VBA_HISTORY_DESTRUCTION`).
    -   **Unversioned COM ProgID**: Versioned `CSTStudio.Application.<digits>`
        strings are blocked (`VERSIONED_COM_PROGID`); use
        `CSTStudio.Application` or `cst.interface.DesignEnvironment`.
-   **Sandbox & Filesystem Blocklist**:
    -   **VBA**: Blocks `Shell`, `ShellExecute`, `WScript.Shell`,
        `CreateObject`, `GetObject`, Win32 `Declare Function/Sub`, `SendKeys`,
        `Kill`, `RmDir`, `FileSystemObject`, `Name ... As`, registry calls
        (`RegWrite`, `SaveSetting`, ``HKLM\`, ``HKCU\`), `Environ()`, and
        `SaveAs` / `Open` outside the job workdir.
    -   **Python & CLI**: Blocks `subprocess`,
        `os.system`/`popen`/`spawn`/`exec`/`kill`, `ctypes`/`cffi`,
        `socket`/`http`/`urllib`/`requests`, `win32com`/`winreg`,
        `eval`/`exec`/`compile`/`__import__`, dynamic/dunder `getattr`,
        `os.environ` / `sys.modules` mutation, `..` traversal, deletes/writes
        outside the job workdir, shell metacharacters (`; & | > <`),
        `taskkill`/`Stop-Process`, and license tampering (`CSTD_LICENSE_FILE`,
        `CST_LICENSE_FILE`, `LM_LICENSE_FILE`, `lmdown`, `lmremove`).
-   **Documented-Only (`doc-only`) Syntax Warnings**:
    -   Catalog entries and typed/generic tools emit
        `"documented syntax, not yet live-verified"` warnings when using
        documented-only solver or import branches: CLI `run_solver`
        `frequency_domain` (`-f`), `eigenmode` (`-e` / `EigenmodeSolver`),
        `integral_equation` (`-i` / `IESolver`), and `asymptotic` (`-a` /
        `AsymptoticSolver`), `EDAImport` (ODB++ / IPC-2581 VBA PCB import), and
        feature-gated `FEST3D` / `SPARK3D` workflows (versus live-verified Time
        Domain `--hide -m -r` / `Solver`, `FDSolver` VBA setup,
        `SimulationTask`, `cst.eda.pcb_api`, and `idemmp_*.exe`).
