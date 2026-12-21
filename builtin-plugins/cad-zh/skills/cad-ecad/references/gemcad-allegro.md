---
name: gemcad-allegro
description: >-
  PCB layout, schematic capture, and ECAD-MCAD co-design in Cadence Allegro X,
  OrCAD X / Capture (SPB 24.1), and DE-HDL on Windows via GemCAD. Use for
  server PCB, dev board, or board layout tasks (explicitly or implicitly in
  Allegro/OrCAD): dev board, schematic, PCB layout, netlist, stackup,
  impedance, diff pair, serpentine, length match, via, microvia, backdrill,
  padstack, antipad, keepout, void, copper pour, BGA breakout, PCIe,
  DDR/LPDDR, SerDes, USB-C, power tree, buck, LDO, PMIC, MCU, SoC, SI/PI, PDN,
  ERC, DRC, DFM, Gerber, ODB++, IDX, STEP, live PCB session, .brd, .dsn, .opj,
  .mcm, .sip, .cpm, .csa, .dcf, pst*.dat, axl* SKILL. Don't use if KiCad/Ngspice
  explicitly requested.
metadata:
  publisher: google
---

# Cadence Allegro X / OrCAD X (SPB 24.1) Engineering Co-Pilot


The `allegro` adapter connects directly to **Cadence Allegro X / OrCAD X (SPB
24.1)** (`allegro.exe`, `extracta.exe`, `step_out.exe`) on your local or paired
Windows workstation (`127.0.0.1:18786..18789`), sharing a single stateful
`AllegroStatefulSession` harness across interactive sessions and evaluations.


--------------------------------------------------------------------------------

## 1. Zero-Poking & Non-Destructive Hardware Engineer Rules

-   **Zero Terminal Poking**: Never run `tasklist`, `Get-Process`, `dir`, or
    ad-hoc scripts to hunt for `allegro.exe`, `CDSROOT`, or `.brd` files. Always
    invoke `allegro_list_windows_sessions_and_boards`,
    `allegro_git_and_storage_status`, `allegro_entitlement_audit`, or
    `gemcad_status(adapter="allegro")`.
-   **Respect `.lck` Lock Files & Open Desktop Boards**:
    -   Cadence Allegro writes binary `<board>.brd.lck` lock files whenever an
        engineer has a board open in `allegro.exe`.
    -   Always check `allegro_git_and_storage_status(windows_path=...)` first.
    -   Default to `allegro_attach_or_open_board(mode="working_copy", ...)` when
        analyzing, prototyping routes, or exporting 3D `.STEP` / `.IDX`
        baselines so all `.brd` + `.pad`/`.psm`/`.dra` footprint dependencies
        are cloned into `C:\cad_pool\gemcad_sandboxes\allegro_*` without
        colliding with `.lck` locks or dirtying Git working trees.
    -   Only use `mode="in_place"` when the user explicitly requests editing an
        unlocked board on disk, or `mode="attach_live"` when collaborating with
        an active desktop Allegro session (`protect_user_session = True`).
-   **Shared Cadence Libraries First & Safe-by-Default Write Guard**:
    -   Always call `allegro_libraries(action="discover")` and
        `allegro_libraries(action="search", query=...)` before building
        footprints, padstacks, or symbols from scratch so existing configured
        parts (`CDS_SITE`, `CDS_LIB`, and `~/pcbenv/env`
        `psmpath`/`padpath`/`devpath`) are reused automatically.
    -   Batch `allegro.exe -nograph -safe` automatically forwards the discovered
        `psmpath`, `padpath`, `devpath`, and `steppath` via `axlSetVariable`
        while isolating interactive `allegro.ilinit` hooks (set
        `use_safe_mode=False` on `allegro_execute_skill` only when site
        `allegro.ilinit` macros are explicitly required).
    -   **Released libraries are read-only by default**: A writable
        project-local `local_lib` sandbox overlay is prepended ahead of central
        library paths, blocking unapproved writes into central/released library
        roots (`blocked_central_library_write`). When a part is missing or needs
        a library update, **ask the engineer** whether to create it in
        `local_lib` or explicitly opt in with `allow_library_write=True` on a
        dedicated review branch.
-   **Never Silently Fall Back to KiCad on Greenfield Boards**:
    -   For vendor-neutral board prompts when Cadence Allegro is available or a
        Windows workstation is paired, do not silently default to
        `kicad_pcb_and_drc`. Confirm upfront with the engineer whether to use
        Cadence Allegro or prototype in KiCad.
-   **Windows Bridge Reconnect (`needs_ssh_reconnect`)**:
    -   If an `allegro_*` tool returns `status="needs_ssh_reconnect"`, surface
        the reconnect instructions from `gemcad_setup(adapter="allegro")` and
        never silently switch to another ECAD suite when the engineer is asking

--------------------------------------------------------------------------------


## 2. Licensing & Environment Diagnostics

-   Call `allegro_entitlement_audit(probe_flexnet=True)` to verify SPB 24.1
    binaries (`allegro.exe`, `extracta.exe`, `step_out.exe`), configured
    `CDS_LIC_FILE` FlexNet license server reachability, and the bundled `axl*`
    SKILL API catalog.

--------------------------------------------------------------------------------

## 3. All 13 `allegro_*` MCP Tools (+ 3 Hub Tools)

-   **Hub Control (3)**:
    -   `gemcad_status(adapter="allegro")`, `gemcad_setup(adapter="allegro")`,
        `gemcad_session(adapter="allegro",
        action="info"|"release"|"switch_backend"|"ensure_tunnel"|"reload_tools")`
-   **Hardware Sessions & Git / Lock Safety (3)**:
    -   `allegro_list_windows_sessions_and_boards`: Lists live `allegro.exe`,
        `concepthdl.exe`/`nconcepthdl.exe`, and `capture.exe` Windows sessions
        and scans directories for `.brd`/`.mcm`/`.sip` boards and `.lck` locks.
    -   `allegro_attach_or_open_board`: Opens a board in `working_copy`
        (default), `attach_live`, `in_place` (guarded against `.lck` and central
        library roots), or `detach`.
    -   `allegro_git_and_storage_status`: Inspects `.lck` lock files, read-only
        permissions, and Git branch/dirty status.
-   **Stateful SKILL, Libraries, Routing, DRC & ECAD-MCAD Export (10)**:
    -   `allegro_session_info`: Worker lease slot/port, active `.brd` path,
        health.
    -   `allegro_entitlement_audit`: Queries SPB 24.1 binaries, FlexNet `lmstat`
        seats, and the bundled SPB 24.1 `axl*` SKILL catalog.
    -   `allegro_libraries`: Discovers configured Cadence libraries
        (`action="discover"`), searches footprints/padstacks/parts
        (`action="search"`), and imports Packager-XL `pst*.dat` netlists via
        `netrev.exe` (`action="import_netlist"`) with read-only protection on
        central libraries and a writable `local_lib` overlay.
    -   `allegro_new_or_open_board`: Creates a fresh millimeter `.brd` with
        `BOARD GEOMETRY/OUTLINE` or stages an existing `.brd`.
    -   `allegro_inspect_board_and_stackup`: Extracts board extents, units,
        `axlGetXSection()` physical copper/dielectric stackup, component
        placement, net/via/cline counts, and renders a 2D board overview PNG
        (`viewport_png`).
    -   `allegro_query_drc_and_dfm`: Runs `axlDRCUpdate(t)` and returns active
        DRC counts, violation coordinates, unrouted nets, and DRC-highlighted
        PNG.
    -   `allegro_execute_skill`: Runs fast static parenthesis/quote/syntax
        validation (`check_skill_parentheses_and_syntax`, catching multi-pair
        `setq`, double-paren non-function calls, `axlCns*` casing typos, and
        `sprintf`/`fprintf`/`printf` `%` mismatches), enforces the central
        library write guard (`allow_library_write=False` default), injects
        discovered library search paths into `-safe` batch sessions, and
        executes pure native `axl*` SKILL inside `axlDBTransactionStart` /
        `Commit` / `Rollback`. Defaults to `include_board_summary=False` and
        `run_drc=False` for fast iterative loops (call
        `allegro_query_drc_and_dfm` for full DRC closure). Supports
        `auxiliary_files_json` and `read_output_files_json` for single-call
        sandbox file upload/download (never chunk large `.il` scripts via SKILL
        `outfile`).
    -   `allegro_place_and_route_primitives`: Creates nets (`axlDBCreateNet`),
        routed clines (`axlPathStart`/`axlPathLine`/`axlDBCreatePath`), and
        dynamic or static copper pours (`axlDBCreateShape`).
    -   `allegro_control_viewport_and_render`: Renders an inspection
        `viewport_png` for `'all_etch'`, `'top'`, or `'bottom'`.
    -   `allegro_export_ecad_mcad_package`: Runs native
        `step_out.exe -p AP214` + `axlIdxOut` ProSTEP `.IDX` baseline +
        `release_manifest.json` so SolidWorks, Creo, or NX can verify 3D
        enclosure clearances or prepare PLM releases.
    -   **Thin Native Cadence Batch CLI Passthrough (`spif_batch`, SPECCTRA)**:
        Invoke native SPB 24.1 batch utilities such as `spif_batch` and the
        **SPECCTRA** autorouter (`.dsn`/`.do`/`.ses` batch flows) directly
        through the Windows bridge without mutating central libraries.

--------------------------------------------------------------------------------

## 4. Essential Native `axl*` SKILL Modeling Rules

1.  **Pure Native SKILL Only**: Never synthesize fake Gerber/DRC numbers in
    Python. Always execute real `axl*` SKILL through `allegro_execute_skill` or
    `allegro_place_and_route_primitives` (`STRICT_REAL_SOLVE = True`).
2.  **Design Units & Coordinates**: Set or verify millimeter units first
    (`axlDBChangeDesignUnits("millimeters" 4)` or check `d_dsn->prop->UNITS`).
    SKILL points use `x:y` pair syntax inside `list(x0:y0)` (e.g.
    `axlPathStart(list(10.0:15.0) 0.25)`).
3.  **Transactional Mutations & DRC Closure**: Keep `mutating=True` on all
    database edits so failed SKILL expressions cleanly roll back via
    `axlDBTransactionRollback` without corrupting `.brd` state. Always verify
    `drcs_active == 0` via `allegro_query_drc_and_dfm()` and inspect the
    rendered `viewport_png` with `read_file` before exporting deliverables.
4.  **Non-Destructive DRC Remediation**: Before deleting any DRC-flagged via,
    trace, or copper shape, inspect its net and electrical intent (e.g., PDN,
    return-path, or thermal stitching vias that require a bounding copper shape
    or plane tie rather than deletion). Never clear DRCs by blindly deleting
    functional features.
5.  **Zero Silent Omissions in Diffs & Audits**: In multi-layer or multi-sheet
    board audits, stackup comparisons, and layout diffs, explicitly account for
    every layer, sheet, and net group (marking unchanged items as unchanged)
    rather than silently omitting them.

--------------------------------------------------------------------------------


## 6. Verified Cadence SPB 24.1 & SKILL Gotchas

-   **Locked `.brd` files (`.lck`)**:
    -   *Symptom*: In-place open or save fails or risks corrupting an active
        layout session when a sibling `.lck` file exists.
    -   *Root cause*: Cadence Allegro holds exclusive file locks on open boards.
    -   *Rule*: Default to `mode="working_copy"` for closed/locked boards and
        use `mode="attach_live"` only when intentionally collaborating in the
        engineer's open `allegro.exe` window.
    -   *Evidence*: Live Windows Cadence SPB 24.1 HF010 desktop bridge runs.
-   **Central Library Read-Only Protection (`CDS_LIB`)**:
    -   *Symptom*: Unintended writes into shared padstack/symbol repositories
        pollute released libraries.
    -   *Root cause*: Central `psmpath`/`padpath` directories are shared across
        boards.
    -   *Rule*: Keep new/custom footprints in the project-local `local_lib`
        sandbox overlay unless the engineer explicitly approves
        `allow_library_write=True`.
    -   *Evidence*: Live Windows Cadence SPB 24.1 library overlay runs.
-   **Dense 30+ Layer Board Preview Cap**:
    -   *Symptom*: `allegro_inspect_board_and_stackup` omits traces/vias on
        dense multi-layer boards.
    -   *Root cause*: Interactive viewport preview caps geometry at 120 vias /
        250 trace segments to keep tool payloads bounded.
    -   *Rule*: Use native `extracta.exe` batch extraction for full-board
        net/via/trace extraction on high-density server boards.
    -   *Evidence*: Live Windows Cadence SPB 24.1 high-density `.brd` audits.
-   **`axlOpenDesign` Keyword Arguments (No `?noConfirm`)**:
    -   *Symptom*: Positional `axlOpenDesign("board.brd" "wf")` or
        `axlOpenDesign(?design "..." ?mode "wf" ?noConfirm t)` fails with
        `unrecognized keyword - ?noConfirm` or missing `?design`.
    -   *Root cause*: `axlOpenDesign` requires `?design` / `?mode` keywords and
        does not accept `?noConfirm` (only `axlSaveDesign` accepts
        `?noConfirm t`).
    -   *Rule*: Call `axlOpenDesign(?design "<path>" ?mode "wf")` without
        `?noConfirm`, or use `axlOpenDesignForBatch("<path>" "wf")` in batch
        scripts.
    -   *Evidence*: Live Windows Cadence SPB 24.1 SKILL sessions.
-   **`axlDiffPair` List Argument Crash (`0xC0000005`)**:
    -   *Symptom*: Passing a net-name list to `axlDiffPair` crashes
        `allegro.exe` with an access violation.
    -   *Root cause*: `axlDiffPair(dpName posNetName negNetName)` expects 3
        string arguments, not a list.
    -   *Rule*: Pass 3 strings `axlDiffPair("DP_NAME" "POS_NET" "NEG_NET")`.
    -   *Evidence*: Live Windows Cadence SPB 24.1 differential-pair SKILL runs.
-   **`axlDBTransactionRollback(mark)` & Nullable DRC Fields**:
    -   *Symptom*: Calling `axlDBTransactionRollback()` with 0 args fails, or
        looping `dsn->drcs` hits `nil` on `d->name` / `d->xy`.
    -   *Root cause*: Transaction APIs require the `mark` from
        `axlDBTransactionStart()`, and DRC dbids can have `nil` `name`/`xy`.
    -   *Rule*: Always pass `mark` to commit/rollback; guard DRC fields with
        `(d->name || "")` and `when(d->xy ...)`.
    -   *Evidence*: Live Windows Cadence SPB 24.1 dry-run & DRC audit sessions.
-   **SPECCTRA `-nog` & `dbdoctor -drc` Over `batch_drc`**:

    -   *Symptom*: Running `specctra`/`router` without `-nog` or running
        `batch_drc` stalls headless batch sessions.
    -   *Root cause*: GUI mode blocks headless workers, and `batch_drc` is
        unreliable compared to `dbdoctor -drc` / SKILL `axlDRCUpdate`.
    -   *Rule*: Always pass `-nog` to `specctra`/`router`; prefer
        `allegro_query_drc_and_dfm(recompute_drc=True)` or
        `dbdoctor -drc -no_backup` over `batch_drc`.
    -   *Evidence*: Live Windows Cadence SPB 24.1 headless routing & DRC runs.

-   **`spif_batch` Requires `-i <board.brd>` (Never Positional Input)**:

    -   *Symptom*: `spif_batch -o <out.dsn> <board.brd>` hangs repeating
        `Layout (*.brd):` until timeout, or `-e` fails invalid switch.
    -   *Root cause*: `spif_batch` accepts only `[iorch]` flags and ignores
        positional `.brd` paths, prompting stdin when `-i` is omitted.
    -   *Rule*: Always pass `spif_batch -i <board.brd> -o <out.dsn>`.
    -   *Evidence*: Live Windows Cadence SPB 24.1 `spif_batch` runs.

## API Lookup

Before guessing Allegro SKILL `axl*` functions or `dbid` properties (or after an
error), call `cad_api_lookup(suite="allegro", query="<symbol or error>")` for
version-verified hints.
