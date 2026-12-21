---
name: gemcad-onshape
description: >-
  Cloud-native 3D mechanical CAD, Variable Studios, Master Sketches, native
  parametric feature trees, FeatureScript, kinematic assemblies, shaded views,
  and STEP/Parasolid/STL exchange in PTC Onshape via GemCAD (zero Windows
  machine required). Use whenever the user shares an Onshape URL
  (cad.onshape.com or enterprise *.onshape.com tenants) or asks to build,
  inspect, edit, render, export, or import Onshape Part Studios, Assemblies,
  Variable Studios, Feature Studios, or Drawings.
metadata:
  publisher: google
---

# PTC Onshape Cloud CAD Skill (`gemcad-onshape`)


Use the 14 `onshape_*` MCP tools (enabled when `ptc_onshape` is active) to drive
**PTC Onshape** directly over HTTPS from Linux, macOS, or Windows — **no Windows
workstation, SSH bridge, or FlexLM tunnel required**.

## 1. First-Time Setup & Authentication (Zero Windows Required)

When Onshape credentials are not configured yet (`onshape_entitlement_audit()`
returns `configured: false`), guide the user through authentication:

1.  **Sign In to Your Onshape Account or Enterprise Tenant**:

    -   Use `https://cad.onshape.com` (personal/Standard/Professional plans) or
        your company's Enterprise tenant (`https://<company>.onshape.com`).
    -   Confirm you have an edit-capable seat (read-only Light seats cannot
        create or modify documents).
    -   Enterprise and organization Onshape tenants may require an org
        administrator to enable API access and raise API call quotas before API
        keys or OAuth calls succeed.


2.  **Authenticate via API Keys OR Native OAuth2 PKCE**:

    -   **Option A — API Key Pair**: Open
        `https://<your-tenant>.onshape.com/user/developer/apiKeys` (or
        `https://cad.onshape.com/user/developer/apiKeys`) and create a new API
        key pair with Read/Write scopes. Copy both the **Access Key** (24 chars)
        and **Secret Key** (48 chars) immediately — Onshape displays the Secret
        Key only once.
    -   **Option B — Native OAuth2 PKCE (Enterprise Orgs Without API Keys)**:
        1.  Configure `GEMCAD_ONSHAPE_OAUTH_CLIENT_ID` and call
            `onshape_entitlement_audit(action="oauth_start")` to generate
            `oauth_authorize_url` and `state` (the PKCE `code_verifier` stays
            local in `onshape_oauth.json` and is never passed in chat/tool
            args).
        2.  Approve access in the browser, then open `gemcad_manage_secrets` for
            key `onshape.oauth_code` so the user enters the callback code
            locally (or set `GEMCAD_ONSHAPE_OAUTH_CODE` in headless CLI) — never
            ask the user to paste OAuth codes in chat — and call
            `onshape_entitlement_audit(action="oauth_exchange_code",
            state="<state>")` (which immediately purges `onshape.oauth_code`).
        3.  Tokens refresh automatically via `action="oauth_refresh"`.

3.  **Store Credentials Securely (Inline OS Keychain Card or `0600` Local
    Config)**:

    -   **Never** ask the user to paste secret keys into chat or pass raw
        `access_key`/`secret_key`/`client_secret` values to `gemcad_setup` or
        `onshape_entitlement_audit`.
    -   **Preferred (Interactive IDE)**: Immediately call
        `gemcad_manage_secrets` to open the local inline OS-keychain vault card
        so the user enters their keys directly without crossing chat or model
        context:

        ```json
        {
          "title": "Onshape API Credentials",
          "keys": [
            {"key": "onshape.access_key", "label": "Onshape Access Key"},
            {"key": "onshape.secret_key", "label": "Onshape Secret Key"}
          ],
          "instructions": "Generate API keys at https://dev-portal.onshape.com."
        }
        ```

        (For OAuth2 confidential clients, store optional
        `onshape.oauth_client_secret` via the same card or
        `GEMCAD_ONSHAPE_OAUTH_CLIENT_SECRET`.)
    -   **Headless / CLI Alternative**: Set
        `ONSHAPE_ACCESS_KEY`/`ONSHAPE_SECRET_KEY` env vars or run a silent shell
        prompt writing `~/.onshape_client_config.yaml` with `chmod 600` (also
        auto-discovers `~/.onshape_credentials.json` and `~/.onshape_env`):

        ```bash
        (
          umask 077
          read -rsp "Onshape Access Key: " AK; echo
          read -rsp "Onshape Secret Key: " SK; echo
          cat > ~/.onshape_client_config.yaml <<EOF
        default_stack: default
        default:
          base_url: https://cad.onshape.com
          access_key: ${AK}
          secret_key: ${SK}
        EOF
          chmod 600 ~/.onshape_client_config.yaml
          unset AK SK
        )
        ```

4.  **Verify Live Connection**:

    -   Call `onshape_entitlement_audit(probe_live=True)` to confirm
        `live_auth_ok: true`, configured host, and edit seat tier.

## 2. Security, Privacy & API Quota Guardrails

-   **Credentials & Tenant Safety**: Never print secret keys in chat or logs.
    Confirm whether confidential designs belong on a private Professional or
    Enterprise tenant rather than public Free-tier workspaces.
-   **Conserve API Quota**:
    -   Prefer consolidated inspection (`onshape_inspect_brep_and_metadata`),
        batched feature creation (`onshape_create_native_features` with a JSON
        array of features), batched material/metadata updates
        (`onshape_set_material_and_metadata(parts_json=...)`), and batched
        assembly ops (`insert_instances` / `add_mate_group`) over many tiny
        one-off REST calls.
    -   For heavy geometric analysis, optimization sweeps, or FEA, export STEP
        once via `onshape_export_cad_and_handoff` (async translation polling
        with exponential backoff `1.0s → 5.0s`) and iterate locally in
        `cadquery_or_build123d_execute` / `calculix_gmsh_run_fea` before
        updating Onshape.
    -   Every `onshape_*` tool returns `api_calls_this_session`.

## 3. Golden Rules of Human-Centric Parametric Onshape CAD

1.  **Top-Down Parametric Architecture (`Variable Studio` -> `Master Sketch` ->
    `Derived`)**:
    -   Create a `variablestudio` tab
        (`onshape_create_or_open_document(action="create_element",
        element_type="variablestudio")`) and define key dimensions (`#wall_t`,
        `#body_radius`, `#bolt_pcd`) with
        `onshape_manage_variables(action="set", ..., merge=True,
        auto_insert=True)`.
    -   `merge=True` is the safe default so incremental edits never wipe
        untouched variables. Use `auto_insert=True` (or `action="link_studio"`
        with optional `target_eid`) so `#variables` link into Part Studios and
        Assemblies.
    -   Build a clean `Master Sketch` Part Studio on `Front`, `Right`, and `Top`
        planes, then reference it in downstream Part Studios via `derived`
        (`importDerived`).
2.  **Native GUI Features Over Opaque Solid Dumps**:
    -   Build custom parts with native `sketch`, `cplane`, `derived`, `extrude`,
        `revolve`, `fillet`, `chamfer`, `shell`, and `mate_connector` via
        `onshape_create_native_features`.
    -   Reserve `onshape_eval_or_edit_featurescript` for read-only
        B-Rep/collision queries (`evCollision`) or reusable parametric Feature
        Studio libraries (`defineFeature`) — never dump static geometry via
        monolithic `opBox`/`opCylinder` FeatureScript blocks.
3.  **`WELL_DEFINED` Sketch Hygiene**:
    -   Anchor directly to the Part Studio Origin (`type="origin"` +
        `COINCIDENT_ORIGIN`); never draw helper sketches for world X/Y/Z axes.
    -   Never pass `"SYMMETRIC"` as a constraint type (invalid in
        `BTMSketchConstraint-2`; use `MIDPOINT` or half-width `DISTANCE`).
    -   **Positive-Magnitude Sign Rule**: `LENGTH`, `DISTANCE`, `RADIUS`, and
        `DIAMETER` expressions must always be positive (`"#offset_x"`, never
        `"-#offset_x"`). Set signed initial coordinates so the solver locks the
        intended direction.
    -   Check `feature_errors` returned by `onshape_create_native_features` and
        fix any `ERROR` or `OVER_DEFINED` feature before proceeding.
4.  **Safe Workspaces**:
    -   Before modifying production documents, branch a `DEV` workspace via
        `onshape_create_or_open_document(action="branch_workspace",
        branch_name="DEV")` so `Main` stays

## 4. Assembly & `importForeign` Gotchas

-   **Keep Translated Backing Tabs Alive**: When uploading a STEP/STL via
    `onshape_import_cad` and referencing it in another Part Studio via
    `importForeign`, do not delete the translated backing tab.
-   **Subassembly Transforms**: Always use `is_relative=True` (or
    `compute_relative_from_current=True` in
    `onshape_assembly_inspect_and_edit(action="transform_occurrences")`) so
    Onshape's SE(3) rotation orthogonality check never throws HTTP 500.
-   **Deleting Stale Instances**: Always pass explicit `instance_ids` to
    `delete_instances` — never filter by `status != "OK"` (healthy instances
    return `status: None`).
-   **Standard Content (Fasteners & Hardware)**:
    -   `onshape_assembly_inspect_and_edit(action="inspect")` reports
        `is_standard_content`, `document_id`, `document_version`,
        `configuration`, and `full_configuration` on each instance.
    -   Browse the catalog with `action="list_standard_content"` (pass
        `params_json='{"query": "ISO 4762", "limit": 25}'`), fetch valid
        sizes/lengths with `action="get_standard_content_parameters"`, insert
        into an assembly via `insert_instance` / `insert_instances` with
        `document_id`, `version_id`, `element_id`, `part_id`, and
        `configuration`, and read/override properties via
        `get_standard_content_metadata` / `set_standard_content_metadata`
        (`apply_to_all_configs=false` by default so edits never overwrite
        unrelated sizes; or pass `specifiers` to configure custom parameters).

## 5. Solving Onshape's FEA Limitation & Multi-Disciplinary Handoffs

-   **Native Onshape cloud FEA solve is UI-only** (no REST endpoint exists to
    trigger the cloud solver or read stress/displacement results).
-   To run real structural, thermal, modal, or buckling FEA on any Onshape part
    or assembly:
    1.  Export exact B-Rep `.step` via
        `onshape_export_cad_and_handoff(export_format="STEP")`.
    2.  Check licensed commercial FEA/CFD solvers first
        (`cae_solvers_entitlement_audit`, `ansys_mechanical_or_fluent_run`,
        `abaqus_or_floefd_run`, `comsol_or_matlab_batch_run`,
        `sw_run_cosmos_fea`), or run zero-license 3D tetrahedral `C3D10` FEA via
        `calculix_gmsh_run_fea` (`STRICT_REAL_SOLVE = True`) when no commercial
        solver is available.
    3.  Render photorealistic hero/cutaway/exploded views via
        `blender_studio_render`, inspect interactively via `gemcad_viewer_open`,
        or hand off `.step` to `sw_*` / `nx_*` / `creo_*` / `kicad_pcb_and_drc`.
-   Always visually inspect Onshape edits with
    `onshape_render_shaded_views(views_csv="iso,front,right,top")` and view the
    saved PNGs via `read_file`.

## 6. Core 14-Tool Workflow

1.  `onshape_session_info` / `onshape_entitlement_audit` — Verify tenant, seat
    tier, credentials, and API call count.
2.  `onshape_list_documents_and_elements` / `onshape_create_or_open_document` —
    Browse folders/documents, open a pasted URL, create tabs
    (`partstudio`/`assembly`/`variablestudio`/`featurestudio`), or branch `DEV`.
3.  `onshape_manage_variables` / `onshape_create_native_features` — Author and
    link Variable Studios (`merge=True`, `auto_insert=True`,
    `action="link_studio"`) and native constrained feature trees (`sketch`,
    `cplane`, `derived`, `extrude`, `revolve`, `fillet`, `chamfer`, `shell`,
    `mate_connector`, `delete_feature`) with `$<alias>` chaining and rollback
    metadata.
4.  `onshape_eval_or_edit_featurescript` — Run read-only FeatureScript queries
    (`evCollision`, B-Rep metrology) or create/edit Feature Studios.
5.  `onshape_inspect_brep_and_metadata` / `onshape_set_material_and_metadata` —
    Inspect parts, bounding boxes, mass/volume, materials, appearances, and
    feature tree health; assign materials, part numbers, and colors in batch
    (`parts_json`).
6.  `onshape_assembly_inspect_and_edit` — Inspect occurrences/mates/BOM
    (including `is_standard_content` & configurations), browse/configure
    Standard Content (`list_standard_content`,
    `get_standard_content_parameters`, `get_standard_content_metadata`,
    `set_standard_content_metadata`), insert batched instances
    (`insert_instances`), apply rigid 4×4 transforms, and create `FASTENED` /
    `REVOLUTE` / `SLIDER` / `CYLINDRICAL` / `PLANAR` mates or `add_mate_group`
    groups.
7.  `onshape_render_shaded_views` — Capture multi-angle shaded PNGs in parallel.
8.  `onshape_export_cad_and_handoff` / `onshape_import_cad` — Exchange `.step`,
    `.stl`, `.x_t` (Parasolid), and `.glb` cleanly across tools.
9.  `onshape_execute_api_or_drawing` — Inspect 2D drawings, export drawing PDFs,
    or execute authenticated Onshape REST v6/v9/v10 calls.

*(For PTC's hosted OAuth FeatureScript MCP server, see
`https://fs-mcp.labs.onshape.app/mcp`.)*

