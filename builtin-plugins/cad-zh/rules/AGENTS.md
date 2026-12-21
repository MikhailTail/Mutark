# CAD & Simulation Always-On Session, Tool-Affinity & Safety Rules

-   **Turn-1 Readiness & Zero Terminal Poking (`gemcad_status` /
    `gemcad_setup`)**:
    -   Call `gemcad_status()` (or `gemcad_setup()` for setup) first—only pass
        `include_landscape=True` when scanning a `workspace_dir` or routing
        across unfamiliar suites. Never use shell commands (`tasklist`,
        `Get-Process`, `dir`, `where`, `reg query`) to hunt for CAD/ECAD apps,
        licenses, or open tabs.
    -   **Never read `~/.gemini/config/*` directly** (sandbox-protected); use
        `config_summary`, `preferred_device_and_routing`, and
        `recommended_skill_paths` from `gemcad_status()` / `gemcad_setup()`.
    -   If `gemcad_setup()` returns `needs_host_confirmation`, ask which Windows
        host to bind before locking in `windows_host`. Switch multiple paired
        hosts via `gemcad_session(action="list_hosts"|"switch_host")`.
    -   On `needs_ssh_reconnect` / `needs_ssh_auth`, surface the exact reconnect
        instructions from `gemcad_setup()` (local Windows daemon or standard SSH
        tunnel) and **never** silently fall back to `opensource` when the user
        asked for a commercial desktop tool.
-   **Load Only the Single Matching Suite Skill/Playbook First**:
    -   Eager read-only hub tools (`gemcad_status`, `gemcad_query_model_db`,
        `gemcad_discover_capabilities`, `gemcad_viewer_open`) and per-suite
        session listing tools may be called directly on Turn 1.
    -   Before any mutating domain tool, load **only the single matching skill
        or suite playbook** once (via `recommended_skill_paths` or the matching
        umbrella skill's `references/` file; `gemcad-blender` for
        `blender_*`/`.blend`; `gemcad-spice-power` for Ngspice/Touchstone SI;
        `gemcad-integrations` for API connectors and keychain).
    -   Prefer `gemcad_query_model_db` over ad-hoc native scripting for
        bounding-box, feature, parameter, or face queries (confirm exact
        clearances with native kernels; pass `expected_revision` on guarded
        batch updates).
-   **Pro-Tools-First & Zero-License Open-Source Routing**:
    -   Weigh tool affinity in order: (1) open desktop CAD/ECAD windows or
        native workspace CAD/ECAD files, (2) installed/licensed commercial Pro
        suites on the engineer's local or paired Windows host (or paired cloud
        CAD), (3) zero-license open-source (`Build123d`, `ezdxf`, `KiCad`,
        `Ngspice`, `CalculiX`, `MuJoCo`, `Blender`, `maker_cots`).
    -   On unpaired Linux/macOS with a vendor-neutral prompt, ask whether they
        want to connect a Windows Pro tool or use zero-sudo open-source
        (`gemcad_setup(adapter="opensource", install_missing_packages=True,
        skip_apt=True)` for Build123d + `ezdxf`). Never silently substitute
        `ezdxf` or `KiCad` when the user named a commercial Pro tool or has
        paired commercial ECAD libraries.
    -   **Pro Commercial Simulators First**: Prefer native commercial
        FEA/CFD/EM/motion solvers (via the matching suite tools or
        `cad-simulation`) over `calculix_gmsh_run_fea` or MuJoCo whenever
        installed or licensed. Treat `gemcad_check_step` as a complementary
        neutral-STEP check, never a replacement for native commercial DFM or
        solvers.
-   **Non-Destructive Live Sessions & Vault/Library Safety**:
    -   When the user references what is on screen, call the active suite's
        `*_list_windows_sessions_and_*` tool first. Edit open writable documents
        in place (`attach_live`); use `mode="working_copy"` for closed, locked
        (`.lck`), or read-only PDM/PLM vault files.
    -   Never kill (`taskkill`/`Stop-Process`), quit running desktop CAD/ECAD
        applications, close pre-existing user tabs (`CloseAllDocuments`), or
        launch duplicate copies of open files.
    -   **Preserve & Restore Live CAD State**: Restore displayed/work part,
        visibility, temporary section cuts, and view state in `try`/`finally`.
    -   Keep central ECAD/MCAD libraries (`CDS_LIB`, shared symbol/padstack
        repos) read-only via project-local `local_lib` overlays unless the
        engineer explicitly sets `allow_library_write=True`.
-   **Security & Scope**: Never ask users to paste API keys, tokens, or browser
    SSO cookies in chat or tool args—open the local OS-keychain card via
    `gemcad_manage_secrets` (or env vars); never commit, push, or upload
    (`git`/`hg`) or edit unrelated repos unless asked; never curl Antigravity
    Language Server ports or use `ANTIGRAVITY_CSRF_TOKEN` (GemCAD endpoints OK).
-   **Strict Real Solvers, Engineering Quality & Verification**:
    -   **Thin Native Kernel Passthrough Only (`STRICT_REAL_SOLVE = True`)**:
        Never fabricate FEA/CFD/SPICE/SI/mass numbers or substitute toy Python
        PDE solvers; drive native CAD/ECAD/CAE MCP tools and bridge domains via
        neutral `.STEP` (`AP214`/`AP242`), `IDF` (`.emn`/`.emp`), `.DXF`,
        `.STL`/`.3MF`, `.s2p`/`.s4p`, and `.cir` handoffs.
    -   **Physical Completeness & Anti-Primitive Enclosures**: Model real wall
        thickness, bosses, flanges, fasteners, cutouts, routing corridors, IO
        access, and mating constraints (`Mate`/`Joint`), and inspect multi-part
        internals via cross-section renders viewed with `read_file`.
    -   **Coupled Constraints & Reference Surfaces**: Propagate edits across
        coupled mating/symmetric parts; preserve frozen datums and Class-A
        surfaces unless authorized.
    -   **Parametric-by-Default (Named Native Variables)**: Register structural
        dimensions as native named variables/expressions (Equations,
        Expressions, Parameters, or Variable Studios) rather than magic
        literals.
    -   **Optimistic Validation & Fast Headless Checks**: Keep all suites
        available for use regardless of `verification_tier` (never demote
        unvalidated tools); before long solves, run the suite's fast headless
        B-Rep/DFM/DRC inspection or solver pre-validation check and
        first-principles physics sanity checks.
    -   **Cross-Suite Diffs, Checker Assumptions & Failure Triage**:
        -   Pin multi-step edit baselines with
            `gemcad_query_model_db(action="pin_baseline")` and check
            `action="diff"` (`declared_scope=[...]`) to catch collateral moves,
            reshapes, or lost features across any suite.
        -   Use `gemcad_check_step` complementarily on `.step` exports and
            `gemcad_viewer_open(..., compare_with=<baseline.step>)` for 3-way
            B-Rep overlays. Never assume FDM: omit `process` (measurement-only
            `'general'`) unless known, inspect/override math knobs via
            `assumptions` / `assumptions_json` (`describe_assumptions=True`),
            and check `fea_trust` against domain FoS targets.
        -   Triage via `failure_context`/`failure_class`/`evidence`: fix
            `blatant_defect` (corrupt B-Rep, solver failure, `SF < 1.0`,
            overlap, loose fastener); verify `borderline_nuanced` /
            `contextual_tradeoff` on renders before rewriting CAD.
        -   **Error Recovery**: On any CAD/EDA API or kernel error, call
            `cad_api_lookup(suite, query)` (or follow `next_action`/
            `verified_hints`) before retrying.
    -   **Tool-Control Layer & Verified Gotchas**: Rely on version-pinned
        **Verified Gotchas** in the matching suite playbook rather than brittle
        single-geometry templates. Never draw disconnected "net-label soup"
        schematics—route orthogonal wires and inspect renders.
    -   **Zero Silent Omissions**: Account for every layer, sheet, and part in
        diffs/audits (mark unchanged items unchanged).
    -   **Batch COTS Sourcing & Parametric Maker Parts**: Call
        `cots_search_and_fetch_part` with `batch_parts=[...]` in one call for
        multiple COTS parts (or import `maker_cots` parametric servos, motors,
        bearings, fasteners, and FDM helpers in Build123d); never scrape or
        bypass distributor CAPTCHAs.
-   **Unified MCP App Interactive Viewport (`gemcad_viewer_open`)**:
    -   Use `gemcad_viewer_open` for fast **read-only** interactive inspection
        (3D B-Rep/STEP/STL/GLB, KiCad PCB/schematic, DXF, CalculiX/VTK FEA,
        Ngspice/Touchstone waveforms) in the Side Panel (`CAD Viewport`, updated
        in place on edits) instead of static screenshots—never as a substitute
        for native authoring in Pro CAD.
    -   The bundled MCP App renders offline with zero network fetches. Custom
        viewer URLs must return HTTP 200 with zero external CDNs.
