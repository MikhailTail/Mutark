# Verified: Ansys Electronics Desktop 2026 R1 HFSS 3D (Driven Terminal, Driven Modal, Eigenmode), PyAEDT 1.7.0,
# non-graphical desktop on Windows, L2 API verification 2026-10-21. Every helper below was
# run on a real test design and read back (props echo, saved .aedt text, solve log, convergence file or exported CSV/Touchstone).
"""HFSS 3D ports, boundaries, mesh operations, setup keys, Eigenmode, and sweeps: verified call forms and traps.

Use as a helper module (standard library + PyAEDT 1.7.0). All values come from
the caller (spec / cfg).

PORTS
  * Terminal design, wave port: wave_port(assignment=<sheet>, reference=[<gnd
  body>], modes=1, impedance=50,
    renormalize=True, name=...) -> terminal "<name>_T1". WITHOUT reference,
    PyAEDT 1.7.0 + AEDT >= 2024.1 creates a
    port without terminals (excitation "<name>:1", reports "St(<name>,...)")
    inside the Terminal design.
  * Modal design, wave port: wave_port(assignment=<sheet or face id>,
  integration_line=[[x0,y0,z0],[x1,y1,z1]],
    modes=1, renormalize=..., name=...); props echo Modes/Mode1/IntLine
    Start/End, CharImp "Zpi".
  * Lumped port: Terminal -> lumped_port(assignment=<sheet>, reference=[<gnd>],
  impedance=50, name=..., deembed=False)
    (props ReferenceConductors, DoDeembed); Modal ->
    lumped_port(assignment=<sheet>, integration_line=[start, stop],
    impedance=50, name=...).
  * Port accuracy / port mesh: setup.props["PortAccuracy"]=<%>,
  ["SetPortMinMaxTri"]=True, ["PortMinTri"],
    ["PortMaxTri"] persist in the .aedt.
  * renormalize=True makes the "Zo(<port>:1)" report and the Touchstone "! Port
  Impedance" comment show the
    renormalizing impedance (50), whereas renormalize=False reports the true
    modal Zo (e.g. 68.949 Ohm).
BOUNDARIES & EXCITATIONS
  * assign_radiation_boundary_to_faces([face ids], name) -> "Radiation".
  * assign_radiation_boundary_to_objects(obj): applies to ALL faces of the
  object. On an air box hollowed by a
    DIELECTRIC body (subtract keep_originals=True) the solve fails: "An internal
    radiation boundary has been
    detected which HFSS does not support". Use outer faces (outer_faces() in
    hfss_geometry_primitives.py) or a
    region object from create_air_region(..., is_percentage=False) (verified:
    Region + assign_radiation_boundary_to_objects
    solved cleanly, S21 = -0.082 dB).
  * Default outer boundary is Perfect E: a stripline box with no boundary
  assigned solved as a closed PEC channel.
  * assign_perfect_h([face_ids], name=...) creates "Perfect H" on the
  symmetry/PMC faces (verified on a 10x4x3 mm
    parallel-plate cell, solved re(Zo)=113.019 Ohm, im(Gamma)=20.958 rad/m).
  * assign_perfect_e([face_id], is_infinite_ground=True, name=...) -> props
  InfGroundPlane=True; combined with
    assign_febi([5 non-ground outer face ids], name="FEBI5") on an airbox over
    an infinite ground, solved cleanly
    (monopole S11 = -11.53 dB at 10 GHz, DirTotal and AntParams CSVs exported).
  * assign_febi(<object name or outer face ids>, name) -> "FE-BI" (props Objects
  / Faces).
  * plane_wave(vector_format="Cartesian", polarization=[Ex,Ey,Ez],
  propagation_vector=[kx,ky,kz], name) +
    edit_sources(assignment={<pw>: ("1V_per_meter", "0deg")},
    field_type="Total"|"Incident"|"Scattered"):
    in an empty FE-BI box, default edit_sources displays Scattered field (0.0
    V/m), whereas field_type="Total" or
    "Incident" reports 0.9821 V/m (~1 V/m).
  * PML boundaries:
      - create_pml_boundaries(airbox_or_faces, ...) creates 17 PML box objects
      around a 5-face airbox on an infinite
        ground (3 mm thickness at 10 GHz) + 5 PML_radiation* boundaries + 36
        PMLGroup entries in .aedt, and solves
        cleanly (S11 = -11.20 dB vs -11.53 dB FE-BI).
      - create_open_region(frequency="10GHz", boundary="PML") creates
      RadiatingSurface + 26 PML_RadiatingSurface_*
        objects + 6 PML_radiation* boundaries with automatic padding.
  * assign_finite_conductivity(assignment, material="copper", ...):
      - Huray roughness: use_huray=True, radius="0.5um", ratio="2.9" -> props
      Radius="0.5um", Ratio="2.9" (solved).
      - Two-sided thin sheet: use_thickness=True, thickness="0.018mm",
      is_two_side=True -> props UseThickness=True,
        Thickness="0.018mm", IsTwoSided=True (solved).
      - Groiss roughness: roughness="1um" (use_huray=False) -> props
      Roughness=1.0 (in um; .aedt Roughness="1mm" if
        passed float 1.0 without unit string, so pass "1um" or verify .aedt
        text).
  * assign_lumped_rlc_to_sheet(assignment, start_point=..., end_point=...,
  rlc_type="Serial", resistance=25,
    inductance=1e-9, name="RLC1") -> type "Lumped RLC", props RLC Type="Serial",
    Resistance="25ohm", Inductance="1e-09H".
MESH OPERATIONS
  * Object3d.solve_inside = True enables internal volume meshing on conductors
  (e.g. copper cylinder: 33,004 tets).
  * mesh.assign_length_mesh(["INNER"], inside_selection=False,
  maximum_length="0.1mm", maximum_elements=10000, name=...)
    works on object names/Object3d. Passing raw int face IDs [16] to
    mesh.assign_length_mesh returns None; for face IDs,
    use app.omeshmodule.AssignLengthOp(["NAME:LFACE", "RefineInside:=", False,
    "Enabled:=", True, "Faces:=", [fid],
    "RestrictElem:=", True, "NumMaxElem:=", "10000", "RestrictLength:=", True,
    "MaxLength:=", "0.1mm"]).
  * mesh.assign_skin_depth([face_ids], skin_depth="2um", maximum_elements=1000,
  tri_max_length="0.05mm", layers_number="2",
    name="SKIN") -> Type="SkinDepthBased", SkinDepth="2um",
    SurfTriMaxLength="0.05mm", NumLayers="2".
  * mesh.assign_curvilinear_elements / assign_surface_mesh_manual(["INNER"],
  surface_deviation="0.005mm",
    normal_deviation="10deg", aspect_ratio=10, name="SURF") ->
    Type="SurfApproxBased", SurfDev="0.005mm", NormalDev="10deg".
SETUP & SWEEPS
  * create_setup(name) + setup.props[...] + setup.update() persists Frequency,
  MaxDeltaS, MaximumPasses,
    MinimumPasses, MinimumConvergedPasses, PercentRefinement, BasisOrder,
    DoLambdaRefine.
  * setup.enable_adaptive_setup_single(freq="10GHz", max_passes=8,
  max_delta_s=0.02) and
    setup.enable_adaptive_setup_multifrequency([2, 5, 10], 0.02).
  * Lambda refinement in MultiFrequency([2, 5, 10], 0.02): initial mesh lambda
  refine produced 51 tets (RMS edge 9.19 mm),
    compared to 6 lambda tets at 2 GHz (RMS edge 12.19 mm) and 173 lambda tets
    at 10 GHz (RMS edge 6.97 mm). To guarantee
    lambda refinement at the highest frequency (10 GHz), put 10 GHz first in the
    list ([10, 5, 2]) or seed with
    enable_adaptive_setup_single("10GHz") before adding multifrequency entries.
  * PortsOnly: in AEDT 2026 R1 + PyAEDT 1.7.0, setup.props["PortsOnly"]=True,
  create_setup(..., PortsOnly=True), and
    oanalysis.InsertSetup("HfssDriven", [..., "PortsOnly:=", True]) all write 0
    occurrences of PortsOnly in the .aedt
    and run a full adaptive solve (5 passes). Always use a 1-pass or
    full-adaptive setup + discrete sweep to extract
    Gamma(port) and Zo(port).
  * Interpolating sweep DC extrapolation: sw.props["ExtrapToDC"]=True and
  sw.props["MinSolvedFreq"]="0.01GHz" +
    sw.update() ONLY persist in .aedt when the sweep starts at 0 Hz
    (start_frequency=0 -> RangeStart='0GHz',
    MinSolvedFreq='0.01GHz'); on a sweep starting at >0 Hz they are silently
    ignored.
  * Eigenmode setup: Hfss(..., solution_type="Eigenmode"),
  setup.props["MinimumFrequency"]="2GHz", ["NumModes"]=3,
    ["MaxDeltaFreq"]=0.5, ["ConvergeOnRealFreq"]=True; select stored-energy mode
    for field plots via
    app.edit_sources({"1": "0Joules", "2": "1Joules", "3": "0Joules"},
    eigenmode_stored_energy=True).
"""


def wave_port_terminal(app, sheet, gnd, name, impedance=50, renormalize=True):
  return app.wave_port(
      assignment=sheet,
      reference=[gnd],
      modes=1,
      impedance=impedance,
      renormalize=renormalize,
      name=name,
  )


def wave_port_modal(
    app, sheet_or_face, start, stop, name, renormalize=True, impedance=50
):
  return app.wave_port(
      assignment=sheet_or_face,
      integration_line=[start, stop],
      modes=1,
      impedance=impedance,
      renormalize=renormalize,
      name=name,
  )


def lumped_port_terminal(app, sheet, gnd, name, impedance=50):
  return app.lumped_port(
      assignment=sheet,
      reference=[gnd],
      impedance=impedance,
      name=name,
      deembed=False,
  )


def lumped_port_modal(app, sheet, start, stop, name, impedance=50):
  return app.lumped_port(
      assignment=sheet,
      integration_line=[start, stop],
      impedance=impedance,
      name=name,
  )


def assign_length_mesh_faces(
    app, face_ids, max_length="0.1mm", max_elements=10000, name="LFACE"
):
  """Assign a surface length mesh directly to integer face IDs via omeshmodule.AssignLengthOp."""
  app.omeshmodule.AssignLengthOp([
      f"NAME:{name}",
      "RefineInside:=",
      False,
      "Enabled:=",
      True,
      "Faces:=",
      [int(f) for f in face_ids],
      "RestrictElem:=",
      max_elements is not None,
      "NumMaxElem:=",
      str(max_elements or 10000),
      "RestrictLength:=",
      True,
      "MaxLength:=",
      str(max_length),
  ])
  return name


def setup_props(app, name, **props):
  """Driven setup with flat keys (Frequency, MaxDeltaS, MaximumPasses, MinimumPasses, ...)."""
  s = app.create_setup(name)
  for k, v in props.items():
    s.props[k] = v
  s.update()
  return s


def interpolating_sweep(
    app,
    setup,
    start,
    stop,
    n,
    name,
    tol=0.1,
    max_sol=250,
    passivity=True,
    causality=False,
    min_solved_freq=None,
    unit="GHz",
):
  """Create an interpolating sweep; if start==0 and min_solved_freq is given, persist MinSolvedFreq in .aedt."""
  sw = app.create_linear_count_sweep(
      setup=setup,
      unit=unit,
      start_frequency=start,
      stop_frequency=stop,
      num_of_freq_points=n,
      name=name,
      save_fields=False,
      sweep_type="Interpolating",
      interpolation_tol=tol,
      interpolation_max_solutions=max_sol,
  )
  sw.props["EnforcePassivity"] = passivity
  sw.props["PassivityErrorTolerance"] = 0.0001
  sw.props["EnforceCausality"] = causality
  if start == 0 and min_solved_freq:
    sw.props["ExtrapToDC"] = True
    sw.props["MinSolvedFreq"] = min_solved_freq
  sw.update()
  return sw


def discrete_sweep(
    app,
    setup,
    start,
    stop,
    step,
    name,
    spot_points=(),
    unit="GHz",
    save_fields=False,
):
  sw = app.create_linear_step_sweep(
      setup=setup,
      unit=unit,
      start_frequency=start,
      stop_frequency=stop,
      step_size=step,
      name=name,
      save_fields=save_fields,
      sweep_type="Discrete",
  )
  for f in spot_points:
    sw.add_subrange("SinglePoints", f, unit=unit)
  return sw


def log_discrete_sweep(app, setup, start, stop, samples, name, unit="GHz"):
  sw = app.create_linear_step_sweep(
      setup=setup,
      unit=unit,
      start_frequency=start,
      stop_frequency=stop,
      step_size=stop - start,
      name=name,
      save_fields=False,
      sweep_type="Discrete",
  )
  sw.add_subrange("LogScale", start, stop, samples, unit=unit, clear=True)
  return sw


def mesh_length(
    app, assignment, max_len, inside=True, max_elems=None, name=None
):
  """props echo: Type LengthBased, RefineInside, RestrictLength, MaxLength, RestrictElem."""
  return app.mesh.assign_length_mesh(
      assignment,
      inside_selection=inside,
      maximum_length=max_len,
      maximum_elements=max_elems,
      name=name,
  )
