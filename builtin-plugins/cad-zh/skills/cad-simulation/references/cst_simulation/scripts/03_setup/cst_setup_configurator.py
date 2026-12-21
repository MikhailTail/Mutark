#!/usr/bin/env python3
"""CST Studio Suite Setup Configurator Library (03_setup).

Provides reusable Python wrappers for Units, Background, Boundaries (PML),
Materials (Dielectric, Lossy Metal, Nonlinear Soft-Magnetic BH), Hex PBA Mesh,
Local Mesh Groups (`Group.Add`, `Group.AddItem`, `With .ItemMeshSettings`),
Excitations (`DiscreteFacePort`, `DiscretePort`), Lumped Elements
(`LumpedFaceElement`), Monitors (`Monitor`, `FarfieldPlot`), Time-Domain Solver
& HPC acceleration (`With Solver`), and Post-Processing (`PostProcess1D`).
"""

from typing import Any, Sequence


class CstSetupConfigurator:
  """High-level configurator for CST Microwave Studio simulation settings."""

  def __init__(self, prj: Any) -> None:
    self.prj = prj
    self.m3d = prj.model3d

  def add_history(self, caption: str, vba_lines: str | Sequence[str]) -> None:
    code = vba_lines if isinstance(vba_lines, str) else '\n'.join(vba_lines)
    self.m3d.add_to_history(caption, code)

  def configure_units_and_background(
      self,
      geom_unit: str = 'mm',
      freq_unit: str = 'GHz',
      time_unit: str = 'ns',
      temp_unit: str = 'Kelvin',
  ) -> None:
    self.add_history(
        'define units and background',
        [
            'With Units',
            f'     .Geometry "{geom_unit}"',
            f'     .Frequency "{freq_unit}"',
            '     .Voltage "V"',
            '     .Resistance "Ohm"',
            '     .Inductance "nH"',
            f'     .TemperatureUnit "{temp_unit}"',
            f'     .Time "{time_unit}"',
            '     .Current "A"',
            '     .Conductance "Siemens"',
            '     .Capacitance "pF"',
            'End With',
            'With Background',
            '     .ResetBackground',
            '     .XminSpace "0.0"',
            '     .XmaxSpace "0.0"',
            '     .YminSpace "0.0"',
            '     .YmaxSpace "0.0"',
            '     .ZminSpace "0.0"',
            '     .ZmaxSpace "0.0"',
            '     .Epsilon "1.0"',
            '     .Mu "1.0"',
            '     .Type "Normal"',
            '     .ApplyInAllDirections "False"',
            'End With',
        ],
    )

  def configure_frequency_and_open_boundaries(
      self, fmin: float | str, fmax: float | str, pml_layers: int = 4
  ) -> None:
    self.add_history(
        'define frequency range', f'Solver.FrequencyRange "{fmin}", "{fmax}"'
    )
    self.add_history(
        'define boundaries and PML',
        [
            'With Boundary',
            '     .Xmin "expanded open"',
            '     .Xmax "expanded open"',
            '     .Ymin "expanded open"',
            '     .Ymax "expanded open"',
            '     .Zmin "expanded open"',
            '     .Zmax "expanded open"',
            '     .Xsymmetry "none"',
            '     .Ysymmetry "none"',
            '     .Zsymmetry "none"',
            '     .ApplyInAllDirections "False"',
            '     .ReflectionLevel "0.0001"',
            '     .MinimumDistanceType "Fraction"',
            f'     .MinimumDistancePerWavelengthNewMeshEngine "{pml_layers}"',
            '     .MinimumDistanceReferenceFrequencyType "User"',
            f'     .FrequencyForMinimumDistance "{fmin}"',
            'End With',
            'FDSolver.ExtrudeOpenBC "True"',
        ],
    )

  def define_dielectric_material(
      self,
      name: str,
      eps_r: float | str,
      tan_d: float | str = 0.0,
      tan_d_freq: float | str = 1.0,
      folder: str = '',
  ) -> None:
    self.add_history(
        f'define dielectric material: {name}',
        [
            'With Material',
            '     .Reset',
            f'     .Name "{name}"',
            f'     .Folder "{folder}"',
            '     .FrqType "all"',
            '     .Type "Normal"',
            '     .MaterialUnit "Frequency", "GHz"',
            '     .MaterialUnit "Geometry", "mm"',
            '     .MaterialUnit "Time", "ns"',
            '     .MaterialUnit "Temperature", "Kelvin"',
            f'     .Epsilon "{eps_r}"',
            '     .Mu "1"',
            '     .Sigma "0.0"',
            f'     .TanD "{tan_d}"',
            f'     .TanDFreq "{tan_d_freq}"',
            '     .TanDGiven "True"',
            '     .TanDModel "ConstTanD"',
            '     .Create',
            'End With',
        ],
    )

  def define_lossy_metal_material(
      self,
      name: str,
      sigma: float | str,
      mu_r: float | str = 1.0,
      folder: str = '',
  ) -> None:
    self.add_history(
        f'define lossy metal: {name}',
        [
            'With Material',
            '     .Reset',
            f'     .Name "{name}"',
            f'     .Folder "{folder}"',
            '     .FrqType "all"',
            '     .Type "Lossy metal"',
            '     .MaterialUnit "Frequency", "GHz"',
            '     .MaterialUnit "Geometry", "mm"',
            '     .MaterialUnit "Time", "ns"',
            f'     .Mu "{mu_r}"',
            f'     .Sigma "{sigma}"',
            '     .LossyMetalSIRoughness "0.0"',
            '     .Create',
            'End With',
        ],
    )

  def configure_global_hex_pba_mesh(
      self,
      steps_per_wave_near: int = 20,
      steps_per_wave_far: int = 10,
      min_step_xyz: float = 0.06,
      small_feature_size: str = '5e-5',
  ) -> None:
    self.add_history(
        'set global hex PBA mesh',
        [
            'With Mesh',
            '     .MeshType "PBA"',
            '     .SetCreator "High Frequency"',
            'End With',
            'With MeshSettings',
            '     .SetMeshType "Hex"',
            '     .Set "Version", 1%',
            f'     .StepsPerWaveNear "{steps_per_wave_near}"',
            f'     .StepsPerWaveFar "{steps_per_wave_far}"',
            f'     .MinStepGeometryX "{min_step_xyz}"',
            f'     .MinStepGeometryY "{min_step_xyz}"',
            f'     .MinStepGeometryZ "{min_step_xyz}"',
            '     .UseSameMinStepGeometryXYZ "1"',
            f'     .SmallFeatureSize "{small_feature_size}"',
            '     .UsePecEdgeModel "1"',
            'End With',
        ],
    )

  def configure_local_mesh_group(
      self,
      group_name: str,
      step_xyz: tuple[str, str, str],
      solid_paths: Sequence[str],
      weight: int = 100,
  ) -> None:
    """Creates a local mesh group and assigns solids with custom Hex step refinements."""
    lines = [
        'MeshSettings.AdjustItemMeshSettingsStart',
        f'Group.Add "{group_name}", "mesh"',
        'With MeshSettings',
        f'     With .ItemMeshSettings ("group${group_name}")',
        '          .SetMeshType "Hex"',
        '          .Set "ConsiderGlobalEdgeRefinement", 1',
        '          .Set "ConsiderGlobalFaceRefinement", 1',
        '          .Set "ConsiderGlobalMaterialRefinement", 1',
        '          .Set "ConsiderGlobalRefinement", 1',
        '          .Set "ConsiderGlobalSnapping", 1',
        (
            f'          .Set "dStepNear", "{step_xyz[0]}", "{step_xyz[1]}",'
            f' "{step_xyz[2]}"'
        ),
        (
            f'          .Set "VolumeRefinementStep", "{step_xyz[0]}",'
            f' "{step_xyz[1]}", "{step_xyz[2]}"'
        ),
        '          .Set "VolumeRefinementType", "ABS_VALUE"',
        f'          .Set "Weight", {weight}',
        '     End With',
        'End With',
    ]
    for sp in solid_paths:
      lines.append(f'Group.AddItem "solid${sp}", "{group_name}"')
    lines.append('MeshSettings.AdjustItemMeshSettingsEnd')
    self.add_history(f'set local mesh group: {group_name}', lines)

  def create_discrete_face_port(
      self,
      port_number: int,
      label: str,
      edge1: tuple[str, int, int],
      edge2: tuple[str, int, int],
      p1_xyz: tuple[str, str, str],
      p2_xyz: tuple[str, str, str],
      impedance: str = '50.0',
  ) -> None:
    self.add_history(
        f'define discrete face port: {port_number} ({label})',
        [
            f'Pick.PickEdgeFromId "{edge1[0]}", "{edge1[1]}", "{edge1[2]}"',
            f'Pick.PickEdgeFromId "{edge2[0]}", "{edge2[1]}", "{edge2[2]}"',
            'With DiscreteFacePort',
            '     .Reset',
            f'     .PortNumber "{port_number}"',
            '     .Type "SParameter"',
            f'     .Label "{label}"',
            f'     .Impedance "{impedance}"',
            '     .VoltageAmplitude "1.0"',
            '     .CurrentAmplitude "1.0"',
            f'     .SetP1 "True", "{p1_xyz[0]}", "{p1_xyz[1]}", "{p1_xyz[2]}"',
            f'     .SetP2 "True", "{p2_xyz[0]}", "{p2_xyz[1]}", "{p2_xyz[2]}"',
            '     .CenterEdge "True"',
            '     .Monitor "True"',
            '     .FaceType "Linear"',
            '     .Create',
            'End With',
        ],
    )

  def create_lumped_face_element(
      self,
      name: str,
      elem_type: str,
      r_ohm: str,
      l_nh: str,
      c_pf: str,
      edge1: tuple[str, int, int],
      edge2: tuple[str, int, int],
      p1_xyz: tuple[str, str, str],
      p2_xyz: tuple[str, str, str],
      folder: str = 'Folder1',
  ) -> None:
    """Creates a 3D LumpedFaceElement between two picked edges."""
    self.add_history(
        f'define lumped face element: {folder}/{name}',
        [
            f'Pick.PickEdgeFromId "{edge1[0]}", "{edge1[1]}", "{edge1[2]}"',
            f'Pick.PickEdgeFromId "{edge2[0]}", "{edge2[1]}", "{edge2[2]}"',
            'With LumpedFaceElement',
            '     .Reset',
            f'     .SetName "{name}"',
            f'     .Folder "{folder}"',
            f'     .SetType "{elem_type}"',
            f'     .SetR "{r_ohm}"',
            f'     .SetL "{l_nh}"',
            f'     .SetC "{c_pf}"',
            f'     .SetP1 "True", "{p1_xyz[0]}", "{p1_xyz[1]}", "{p1_xyz[2]}"',
            f'     .SetP2 "True", "{p2_xyz[0]}", "{p2_xyz[1]}", "{p2_xyz[2]}"',
            '     .Create',
            'End With',
        ],
    )

  def create_field_monitor(
      self, name: str, field_type: str, freq_ghz: float | str
  ) -> None:
    """Creates a 3D Volume Efield, Hfield, or Farfield monitor."""
    self.add_history(
        f'define monitor: {name}',
        [
            'With Monitor',
            '     .Reset',
            f'     .Name "{name}"',
            '     .Dimension "Volume"',
            '     .Domain "Frequency"',
            f'     .FieldType "{field_type}"',
            f'     .MonitorValue "{freq_ghz}"',
            '     .UseSubvolume "False"',
            '     .Create',
            'End With',
        ],
    )

  def configure_time_domain_solver(
      self,
      steady_state_db: int = -40,
      pulse_widths: int = 200,
      use_gpu: bool = True,
      num_gpus: int = 1,
      max_threads: int = 1024,
      active_ports: Sequence[int] = (),
  ) -> None:
    """Configures the Hexahedral Time-Domain solver (`With Solver`) and port excitations."""
    lines = [
        'With Solver',
        '     .Method "Hexahedral"',
        '     .CalculationType "TD-S"',
        '     .StimulationPort "Selected"',
        '     .StimulationMode "All"',
        f'     .SteadyStateLimit "{steady_state_db}"',
        '     .MeshAdaption "False"',
        '     .AutoNormImpedance "False"',
        '     .NormingImpedance "50"',
        f'     .NumberOfPulseWidths "{pulse_widths}"',
        '     .UseParallelization "True"',
        f'     .MaximumNumberOfThreads "{max_threads}"',
        '     .HardwareAcceleration "True"',
        f'     .UseGPU "{str(use_gpu)}"',
        f'     .NumberOfGPUs "{num_gpus}"',
        '     .ResetExcitationModes',
        '     .SParameterPortExcitation "True"',
    ]
    for pnum in active_ports:
      lines.append(
          f'     .ExcitationPortMode "{pnum}", "1", "1.0", "0.0", "default",'
          ' "True"'
      )
    lines.append('End With')
    self.add_history('define time domain solver parameters', lines)
