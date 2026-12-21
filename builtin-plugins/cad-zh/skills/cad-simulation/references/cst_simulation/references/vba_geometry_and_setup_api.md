# CST Studio Suite 3D VBA History & Setup API Reference

This reference documents all 25 `With <Object>` blocks and 41 standalone
`Object.Method` calls used to construct and configure complex 3D Microwave
Studio (`MWS`) models via `prj.model3d.add_to_history(caption, vba_code)`.

--------------------------------------------------------------------------------

## 1. Golden Rule: Persistent `add_to_history` vs Transient Execution

In CST Studio Suite Python automation (`cst.interface`):

-   **ALWAYS use `prj.model3d.add_to_history(caption, vba_code)`** for any 3D
    geometry, WCS, Pick, Material, Mesh, Port, LumpedElement, Monitor, Boundary,
    or Solver configuration change. This writes the step into
    `Model/3D/ModelHistory.json` and `Model/3D/Model.mod` so
    `prj.model3d.Rebuild()` and `prj.model3d.full_history_rebuild()` preserve
    100% of the model.
-   **Singleton Caption Deduplication Trap**: Certain solver setup captions—most
    notably `"define time domain solver acceleration"`—are treated as singletons
    by `add_to_history`: calling
    `add_to_history("define time domain solver acceleration", code)` a second
    time replaces the earlier entry with that caption rather than appending a
    second entry. Give each history step a unique caption (e.g.,
    `"define time domain solver acceleration: pass 2"`) if you need multiple
    distinct entries preserved in `ModelHistory.json`.
-   Wrap bulk multi-step loops in `prj.model3d.BeginHide()` and
    `prj.model3d.EndHide()` with `de.set_quiet_mode(True)` to suppress UI
    redraws and dialog popups.
-   Define parametric variables with
    `prj.model3d.StoreParameter(name, expr_str)` before referencing them inside
    VBA history strings (e.g., `.Zrange "9.25", "9.25+TC*0.001"`).

--------------------------------------------------------------------------------

## 2. Units, Background, Frequency Range, and Boundaries

### 2.1 `With Units`

Configures project units for geometry, frequency, time, temperature, and circuit
quantities.

```vb
With Units
     .Geometry "mm"
     .Frequency "GHz"
     .Voltage "V"
     .Resistance "Ohm"
     .Inductance "nH"
     .TemperatureUnit "Kelvin"
     .Time "ns"
     .Current "A"
     .Conductance "Siemens"
     .Capacitance "pF"
     .SetResultUnit "frequency", "frequency", ""
End With
```

### 2.2 `With Background`

Defines the surrounding medium and bounding box padding.

```vb
With Background
     .ResetBackground
     .XminSpace "0.0"
     .XmaxSpace "0.0"
     .YminSpace "0.0"
     .YmaxSpace "0.0"
     .ZminSpace "0.0"
     .ZmaxSpace "0.0"
     .ThermalType "Normal"
     .ThermalConductivity "0"
     .Epsilon "1.0"
     .Mu "1.0"
     .Type "Normal"
     .ApplyInAllDirections "False"
End With
```

### 2.3 `Solver.FrequencyRange`

Sets the global simulation frequency span (`fmin`, `fmax` in project frequency
units).

```vb
Solver.FrequencyRange "0.6", "5"
```

### 2.4 `With Boundary` & `FDSolver.ExtrudeOpenBC`

Configures the 6 boundary conditions (`electric`, `magnetic`, `open`,
`expanded open`, `periodic`) and PML reflection settings.

```vb
With Boundary
     .Xmin "expanded open"
     .Xmax "expanded open"
     .Ymin "expanded open"
     .Ymax "expanded open"
     .Zmin "expanded open"
     .Zmax "expanded open"
     .Xsymmetry "none"
     .Ysymmetry "none"
     .Zsymmetry "none"
     .ApplyInAllDirections "False"
     .ReflectionLevel "0.0001"
     .MinimumDistanceType "Fraction"
     .MinimumDistancePerWavelengthNewMeshEngine "4"
     .MinimumDistanceReferenceFrequencyType "User"
     .FrequencyForMinimumDistance "0.6"
End With

FDSolver.ExtrudeOpenBC "True"
```

--------------------------------------------------------------------------------

## 3. Materials (`With Material`, `Material.Delete`, `Solid.ChangeMaterial`)

### 3.1 Dielectric Material (`Type "Normal"`)

```vb
With Material
     .Reset
     .Name "Sub_FR4"
     .Folder "PCB_Materials"
     .FrqType "all"
     .Type "Normal"
     .MaterialUnit "Frequency", "GHz"
     .MaterialUnit "Geometry", "mm"
     .MaterialUnit "Time", "ns"
     .MaterialUnit "Temperature", "Kelvin"
     .Epsilon "3.42"
     .Mu "1"
     .Sigma "0.0"
     .TanD "0.008"
     .TanDFreq "1"
     .TanDGiven "True"
     .TanDModel "ConstTanD"
     .SetConstTanDStrategyEps "AutomaticOrder"
     .ConstTanDModelOrderEps "1"
     .DispersiveFittingSchemeEps "Nth Order"
     .MaximalOrderNthModelFitEps "10"
     .ErrorLimitNthModelFitEps "0.1"
     .Colour "0", "0.509804", "0.235294"
     .Wireframe "False"
     .Reflection "False"
     .Allowoutline "True"
     .Transparentoutline "False"
     .Transparency "5"
     .Create
End With
```

### 3.2 Lossy Metal (`Type "Lossy metal"`)

```vb
With Material
     .Reset
     .Name "Shield_SUS304"
     .Folder "Metals"
     .FrqType "all"
     .Type "Lossy metal"
     .MaterialUnit "Frequency", "GHz"
     .MaterialUnit "Geometry", "mm"
     .MaterialUnit "Time", "ns"
     .MaterialUnit "Temperature", "Kelvin"
     .Mu "1.0"
     .Sigma "1.39e6"
     .LossyMetalSIRoughness "0.0"
     .Colour "0.75", "0.75", "0.75"
     .Transparency "0"
     .Create
End With
```

### 3.3 Nonlinear Soft-Magnetic B-H Curve (`ResetHBList` / `AddNonlinearCurveValue` / `GenerateNonlinearCurve`)

```vb
With Material
     .Reset
     .Name "Ferrite_Sheet"
     .Folder "Magnetics"
     .FrqType "static"
     .Type "Normal"
     .Epsilon "1"
     .Mu "1000"
     .ResetHBList
     .SetNonlinearCurveType "Soft-Magnetic-BH"
     .AddNonlinearCurveValue "0.0", "0.0"
     .AddNonlinearCurveValue "15.92", "0.045"
     .AddNonlinearCurveValue "31.83", "0.49"
     .GenerateNonlinearCurve
     .FrqType "all"
     .Type "Normal"
     .Epsilon "10"
     .Mu "1"
     .TanD "0.3"
     .TanDFreq "1"
     .TanDGiven "True"
     .Create
End With
```

### 3.4 Assigning & Deleting Materials

```vb
Solid.ChangeMaterial "component1:shield_can", "Shield_SUS304"
Material.Delete "Unused_Material_Name"
```

--------------------------------------------------------------------------------

## 4. Component Hierarchy (`Component.*`, `Solid.ChangeComponent`)

```vb
Component.New "Component1"
Component.New "Component1/Sub_Assembly"
Component.Rename "Component1/Old_Name", "Component1/New_Name"
Solid.ChangeComponent "Component1:part_a", "MLB"
Component.Delete "Temporary_Component"
```

--------------------------------------------------------------------------------

## 5. Working Coordinate System (`WCS`) & Topology Picking (`Pick`)

### 5.1 `WCS` Operations

CST primitives (`Brick`, `Extrude`, `Polygon`, `Rectangle`) are drawn in the
active coordinate system (`local` when `WCS.ActivateWCS "local"` is active, or
`global` when `WCS.ActivateWCS "global"` is active).

```vb
WCS.ActivateWCS "local"

With WCS
     .SetNormal "0", "0", "1"
     .SetOrigin "-10.5", "24.0", "1.2"
     .SetUVector "1", "0", "0"
End With

WCS.MoveWCS "local", "0.0", "0.0", "0.15"

' Align WCS directly to a picked face, edge, or point:
Pick.PickFaceFromId "Component1:housing", "42"
WCS.AlignWCSWithSelected "Face"

Pick.PickEndpointFromId "Component1:housing", "18"
WCS.AlignWCSWithSelected "Point"

WCS.ActivateWCS "global"
```

### 5.2 Topology `Pick` Methods

Used to select vertices, edges, midpoints, or faces before
`WCS.AlignWCSWithSelected`, `Extrude` (`Mode "Picks"`), `Solid.SliceShape`,
`DiscreteFacePort`, `DiscretePort`, `LumpedFaceElement`, `Transform`, or
`Align`.

```vb
Pick.ClearAllPicks
Pick.ForceNextPick
Pick.NextPickToDatabase "1"
Pick.PickFaceFromId "MLB:ground_plane", "12"
Pick.PickEdgeFromId "MLB:feed_trace", "5", "5"
Pick.PickEndpointFromId "MLB:feed_trace", "3"
Pick.PickMidpointFromId "MLB:slot_wall", "8"
Pick.PickPointFromIdOn "MLB:via_pad", "Face", "1"
Pick.ChangeVertexId "MLB:feed_trace", "2", "3"

With Pick
     .PickEndpointFromId "MLB:shield_frame", "14"
End With
```

> **How `Pick.NextPickToDatabase "N"` works**: Stores the immediately following
> pick in internal database slot `N`, allowing subsequent expressions (like
> `Brick` or `Extrude` ranges) to reference the picked point's coordinates via
> `xp(N)`, `yp(N)`, `zp(N)` or `dist2d(1, 2)` / `dist3d(1, 2)`!

--------------------------------------------------------------------------------

## 6. 3D Geometry Primitives, Curves, Extrusions & CAD B-Rep (`SAT`)

### 6.1 `With Brick`

Creates an axis-aligned box in the active WCS (supports expressions using
`xp(N)`, `yp(N)`, `zp(N)` or project parameters like `TC`).

```vb
With Brick
     .Reset
     .Name "pad_bridge"
     .Component "MLB"
     .Material "Copper_annealed"
     .Xrange "xp(1)", "xp(2)"
     .Yrange "yp(1)-0.2", "yp(1)+0.2"
     .Zrange "0", "0.035"
     .Create
End With
```

### 6.2 `With Extrude` (Mode `"pointlist"` vs Mode `"Picks"`)

-   **Mode `"pointlist"`**: Extrudes a 2D closed polygon profile defined by
    `.Point`, `.LineTo`, and `.RLine` along `Zrange` or `Height`.

```vb
With Extrude
     .Reset
     .Name "Cover_Shield"
     .Component "Component1"
     .Material "CPSA"
     .Mode "pointlist"
     .Zrange "9.25", "9.25+TC*0.001"
     .Point "-24.5", "65.1"
     .LineTo "-18.2", "65.1"
     .LineTo "-18.2", "71.4"
     .RLine "-6.3", "0.0"
     .LineTo "-24.5", "65.1"
     .Create
End With
```

-   **Mode `"Picks"`**: Extrudes an existing picked 3D face
    (`Pick.PickFaceFromId`).

```vb
Pick.PickFaceFromId "CPSA:gasket", "6"
With Extrude
     .Reset
     .Name "gasket_ext"
     .Component "CPSA"
     .Material "CPSA"
     .Mode "Picks"
     .Height "0.12"
     .Twist "0.0"
     .Taper "0.0"
     .UsePickedFace "True"
     .DeleteBaseFaceSolid "False"
     .ClearPickedFace "True"
     .Create
End With
```

### 6.3 2D/3D Curves & Sheet Covering (`With Polygon`, `With Rectangle`, `With CoverCurve`, `Curve.DeleteCurveItem`)

```vb
With Polygon
     .Reset
     .Name "polygon1"
     .Curve "curve1"
     .Point "-24.5", "65.1"
     .LineTo "-18.2", "65.1"
     .LineTo "-18.2", "71.4"
     .LineTo "-24.5", "65.1"
     .Create
End With

With Rectangle
     .Reset
     .Name "rect1"
     .Curve "curve1"
     .Xrange "-10.0", "10.0"
     .Yrange "-5.0", "5.0"
     .Create
End With

With CoverCurve
     .Reset
     .Name "sheet_cover"
     .Component "Component1"
     .Material "PEC"
     .Curve "curve1:polygon1"
     .DeleteCurve "True"
     .Create
End With

Curve.DeleteCurveItem "curve1", "rect1"
```

### 6.4 CAD / ACIS Subproject Import (`With SAT`)

Loads ACIS `.sat` or embedded `.cby` (`*N.cby` inside `Model/3D/`) B-Rep
geometry streams.

```vb
With SAT
     .Reset
     .FileName "*2.cby"
     .SubProjectScaleFactor "0.001"
     .ImportToActiveCoordinateSystem "True"
     .ScaleToUnit "True"
     .Curves "False"
     .Read
End With
```

--------------------------------------------------------------------------------

## 7. Booleans, Slicing, Splitting, Transforms & Alignment (`Solid.*`, `Transform`, `Align`)

### 7.1 Boolean & Slicing Operations (`Solid.*`)

```vb
' Boolean union (merges second shape into first):
Solid.Add "MLB:trace_a", "MLB:trace_b"

' Boolean subtraction (subtracts second shape from first, consuming tool shape):
Solid.Subtract "CPSA:foil_body", "CPSA:cutout_tool"

' Slice a solid or entire component along the active local WCS XY plane (Z=0):
Solid.SliceShape "CPSA:foil_body", "CPSA"
Solid.SliceComponent "CPSA"

' Split a disconnected multi-lump body into separate solids:
Solid.SplitShape "CPSA:foil_body", "CPSA"

' Delete a solid:
Solid.Delete "CPSA:cutout_tool"

' Edge blending / chamfering inside With Solid:
With Solid
     .Version 10
     .BlendEdge "0.2"
End With
```

### 7.2 `With Transform` & `With Align`

```vb
With Transform
     .Reset
     .Name "MLB:via_pin"
     .Vector "0.0", "2.54", "0.0"
     .UsePickedPoints "False"
     .InvertPickedPoints "False"
     .MultipleObjects "True"
     .GroupObjects "False"
     .Repetitions "1"
     .MultipleSelection "False"
     .Destination ""
     .Material ""
     .Transform "Shape", "Translate"
End With

With Align
     .Reset
     .Name "Shielding_Can:lid"
     .SetKindOfPickFor "SourcePlane", "Face"
     .SetKindOfPickFor "TargetPlane", "Face"
     .Align "Shape", "Faces"
End With
```

--------------------------------------------------------------------------------

## 8. Global Hex PBA Mesh & Local Mesh Groups (`Mesh`, `Group`, `MeshSettings`, `MeshAdaption3D`)

### 8.1 Global Hexahedral PBA Mesh Configuration

```vb
Mesh.SetCreator "High Frequency"
MeshAdaption3D.SetAdaptionStrategy "Energy"

With Mesh
     .MeshType "PBA"
     .SetCreator "High Frequency"
End With

With MeshSettings
     .SetMeshType "Hex"
     .Set "Version", 1%
     .StepsPerWaveNear "20"
     .StepsPerWaveFar "10"
     .WavelengthRefinementSameAsNear "0"
     .StepsPerBoxNear "15"
     .StepsPerBoxFar "1"
     .MaxStepNear "0.7"
     .MaxStepFar "1.2"
     .ModelBoxDescrNear "maxedge"
     .ModelBoxDescrFar "maxedge"
     .UseMaxStepAbsolute "0"
     .UseRatioLimitGeometry "1"
     .RatioLimitGeometry "50"
     .MinStepGeometryX "0.06"
     .MinStepGeometryY "0.06"
     .MinStepGeometryZ "0.06"
     .UseSameMinStepGeometryXYZ "1"
     .Set "UseMergeThinPECLayerFixpoints", 1
     .Set "UseSameExtendeshForAllDirections", 1
     .SmallFeatureSize "5e-5"
     .EquilibrateOn "1"
     .Equilibrate "1.3"
     .UseCellAspectRatio "0"
     .CellAspectRatio "50.0"
     .UsePecEdgeModel "1"
     .PointAccEnhancement "0"
     .UseSplitComponents "1"
     .EnableSubgridding "0"
     .MoveMeshToFs "0"
End With
```

### 8.2 Local Mesh Groups (`Group.Add`, `Group.AddItem`, `Group.Delete`, `With .ItemMeshSettings`)

Always wrap batch mesh group mutations between
`MeshSettings.AdjustItemMeshSettingsStart` and
`MeshSettings.AdjustItemMeshSettingsEnd`.

```vb
MeshSettings.AdjustItemMeshSettingsStart

Group.Add "MLB_15um", "mesh"

With MeshSettings
     With .ItemMeshSettings ("group$MLB_15um")
          .SetMeshType "Hex"
          .Set "ConsiderGlobalEdgeRefinement", 1
          .Set "ConsiderGlobalFaceRefinement", 1
          .Set "ConsiderGlobalMaterialRefinement", 1
          .Set "ConsiderGlobalRefinement", 1
          .Set "ConsiderGlobalSnapping", 1
          .Set "dStepNear", "0.1", "0.1", "0.015"
          .Set "StepsPerBoxNear", "10", "10", "10"
          .Set "UseSameStepNearXYZ", 0
          .Set "UseStepAndBox", 1
          .Set "VolumeRefinementStep", "0.1", "0.1", "0.015"
          .Set "VolumeRefinementType", "ABS_VALUE"
          .Set "VolumeRefinementValueUseSameXYZ", 0
          .Set "Weight", 100
     End With
End With

Group.AddItem "solid$MLB:layer1_cu", "MLB_15um"
Group.Delete "Obsolete_Mesh_Group"

MeshSettings.AdjustItemMeshSettingsEnd
```

--------------------------------------------------------------------------------

## 9. Excitations & Lumped Elements (`DiscreteFacePort`, `DiscretePort`, `Port.*`, `LumpedFaceElement`, `LumpedElement.*`)

### 9.1 `With DiscreteFacePort` (Edge-to-Edge Face Excitation)

Requires two picked edges (`Pick.PickEdgeFromId`) before creation.

```vb
Pick.PickEdgeFromId "Component1:feed_pad", "4", "4"
Pick.PickEdgeFromId "Component1:gnd_wall", "12", "12"

With DiscreteFacePort
     .Reset
     .PortNumber "1"
     .Type "SParameter"
     .Label "ANT1Corner"
     .Folder ""
     .Impedance "50.0"
     .VoltagePortImpedance "0.0"
     .VoltageAmplitude "1.0"
     .CurrentAmplitude "1.0"
     .SetP1 "True", "-31.12", "69.67", "-2.65"
     .SetP2 "True", "-30.82", "69.37", "-2.65"
     .LocalCoordinates "False"
     .InvertDirection "False"
     .CenterEdge "True"
     .Monitor "True"
     .UseProjection "False"
     .ReverseProjection "False"
     .FaceType "Linear"
     .Create
End With
```

### 9.2 `With DiscretePort` (Point-to-Point Wire Excitation)

Requires two picked endpoints/points (`Pick.PickEndpointFromId` or coordinates)
before creation.

```vb
Pick.PickEndpointFromId "Sub_Board:pin_a", "1"
Pick.PickEndpointFromId "Sub_Board:gnd_b", "2"

With DiscretePort
     .Reset
     .PortNumber "10"
     .Type "SParameter"
     .Label "Tele"
     .Folder ""
     .Impedance "50.0"
     .VoltagePortImpedance "0.0"
     .Voltage "1.0"
     .Current "1.0"
     .SetP1 "True", "-28.14", "55.39", "-8.76"
     .SetP2 "True", "-28.14", "55.39", "-8.50"
     .InvertDirection "False"
     .LocalCoordinates "False"
     .Monitor "True"
     .Radius "0.0"
     .Wire ""
     .Position "end1"
     .Create
End With

Port.RenameLabel "10", "Tele"
Port.Delete "9"
```

### 9.3 `With LumpedFaceElement` & `LumpedElement.Delete`

Places a surface RLC element across two picked edges.

```vb
Pick.PickEdgeFromId "MLB:pad_1", "2", "2"
Pick.PickEdgeFromId "MLB:pad_2", "4", "4"

With LumpedFaceElement
     .Reset
     .SetName "element1"
     .Folder "Folder1"
     .SetType "Inductor"
     .SetR "0"
     .SetL "12"
     .SetC "0"
     .SetGs "0"
     .SetI0 "1e-14"
     .SetT "300"
     .SetRadius "0.0"
     .CircuitFileName ""
     .CircuitId "1"
     .UseCopyOnly "True"
     .UseRelativePath "False"
     .SetP1 "True", "-29.5", "61.2", "-2.4"
     .SetP2 "True", "-29.1", "61.2", "-2.4"
     .UseProjection "False"
     .ReverseProjection "False"
     .Create
End With

LumpedElement.Delete "Folder1/old_element"
```

--------------------------------------------------------------------------------

## 10. Monitors, Farfield Plot, Time-Domain Solver, and Post-Processing (`Monitor`, `FarfieldPlot`, `Solver`, `PostProcess1D`, `Plot`)

### 10.1 3D Field & Farfield Monitors (`With Monitor`, `Monitor.Delete`, `Solver.PrepareFarfields`, `With FarfieldPlot`)

```vb
With Monitor
     .Reset
     .Name "e-field (f=0.8802)"
     .Dimension "Volume"
     .Domain "Frequency"
     .FieldType "Efield"
     .MonitorValue "0.8802"
     .UseSubvolume "False"
     .Coordinates "Structure"
     .SetSubvolume "-40", "40", "-80", "80", "-10", "10"
     .SetSubvolumeOffset "0.0", "0.0", "0.0", "0.0", "0.0", "0.0"
     .SetSubvolumeInflateWithOffset "False"
     .Create
End With

Monitor.Delete "e-field (f=0.7000)"
Solver.PrepareFarfields "True"

With FarfieldPlot
     .Plottype "3D"
     .Vary "angle1"
     .Step "5"
     .Step2 "5"
     .SetPlotMode "Directivity"
     .StoreSettings
End With
```

### 10.2 Time-Domain Solver & Hardware Acceleration (`With Solver`)

```vb
With Solver
     .Method "Hexahedral"
     .CalculationType "TD-S"
     .StimulationPort "Selected"
     .StimulationMode "All"
     .SteadyStateLimit "-40"
     .MeshAdaption "False"
     .AutoNormImpedance "False"
     .NormingImpedance "50"
     .CalculateModesOnly "False"
     .SParaSymmetry "False"
     .StoreTDResultsInCache "False"
     .FullDeembedding "False"
     .SuperimposePLWExcitation "False"
     .UseSensitivityAnalysis "False"
     .NumberOfPulseWidths "200"
     .UseParallelization "True"
     .MaximumNumberOfThreads "1024"
     .MaximumNumberOfCPUDevices "2"
     .RemoteCalculation "False"
     .UseDistributedComputing "True"
     .MaxNumberOfDistributedComputingParameters "64"
     .DistributeMatrixCalculation "True"
     .MPIParallelization "False"
     .HardwareAcceleration "True"
     .UseGPU "True"
     .NumberOfGPUs "1"
     .ResetExcitationModes
     .SParameterPortExcitation "True"
     .SimultaneousExcitation "False"
     .ExcitationPortMode "1", "1", "1.0", "0.0", "default", "True"
     .ExcitationPortMode "2", "1", "1.0", "0.0", "default", "True"
     .ExcitationPortMode "10", "1", "1.0", "0.0", "default", "True"
End With
```

### 10.3 Post-Processing, `Mix 3D Fields` Templates & `Result3D` (`PostProcess1D`, `EvaluateResultTemplates`, `Result3D`, `Plot`)

-   **1D & 2D Cutplane Post-Processing**: Activate built-in 1D operations via
    `PostProcess1D.ActivateOperation` and evaluate 3D monitors on 2D cutplanes
    via `Plot3DPlotsOn2DPlane "True"`.
-   **`Mix 3D Fields` Result Template vs `Result3D` VBA**: CST's preloaded
    `2D and 3D Field Results / - Mix 3D fields` template
    (`Post-Processing: Result Templates > Template Based Post-Processing`, e.g.
    `VecProd(e-field, h-field)`) is persisted in `Model/3D/Model.rpp` &
    `Model.gdc` rather than a `With ...` history block—evaluate configured
    project templates from VBA via `EvaluateResultTemplates` (custom `.rtp`
    `Define` scripts register settings with `StoreTemplateSetting`), or combine
    3D vector monitors directly in post-processing VBA with `Result3D`:

```vb
PostProcess1D.ActivateOperation "vswr", "true"
PostProcess1D.ActivateOperation "yz-matrices", "true"
Plot3DPlotsOn2DPlane "True"
Plot.DrawBox "False"

' Evaluate preloaded Template-Based Post-Processing entries (e.g., Mix 3D Fields in Model.rpp):
EvaluateResultTemplates

' Or combine 3D E/H monitors directly in post-processing VBA via Result3D:
Dim eField As Object, hField As Object
Set eField = Result3D("")
Set hField = Result3D("")
eField.Load "e-field (f=0.8802)_1,1.m3d"
hField.Load "h-field (f=0.8802)_1,1.m3d"
eField.VectorProd hField
eField.Save "mixed_eh_cross_1,1.m3d"
eField.AddToTree "2D/3D Results\Mixed Fields", "ExH (f=0.8802)"
```

--------------------------------------------------------------------------------

## 11. Solver Choice and Planning Notes (General)

General solver selection and setup planning criteria for CST Studio Suite
simulations.

Question                                                             | Solver
:------------------------------------------------------------------- | :-----
Broadband S-parameters of electrically large or open structures, TDR | Time-domain (transient) solver
Resonant, narrowband, or small structures                            | Frequency-domain solver
Radiated emissions, shielding, coupling to antennas                  | Time-domain solver with field monitors
PCB-level SI/PI with imported layout                                 | PCB-specific tools in the suite, or export to a 3D model

State in every plan: version; solver type and mesh type (hexahedral for time
domain and tetrahedral for frequency domain are common defaults); port type
(waveguide vs discrete) and reference; boundary conditions (open, open add
space, electric or magnetic walls) and their distance; and the steady-state
energy criterion for the time-domain solver (`.SteadyStateLimit`, Section 10.2).

Known traps:

-   **Time-domain runs that stop before the energy decays** truncate the
    response and create ripple in S-parameters; check that the energy decay plot
    reaches the criterion.
-   **Open boundaries placed too close** reflect energy back into the model.
-   **Discrete ports across large gaps** add inductance that is not in the real
    circuit.

