# Verified: Clarity 3D Workbench (coax impedance benchmark, 2026-10-18).
# Open a solved .3dem in the GUI for owner review. Launch WITHOUT -b NOGRAPH from a Session 1
# interactive task (pythonw + ../01_launch_session/run_tool_session1.py with wait=false).
# Usage: Clarity3DWorkbench.exe -tcl clarity3d_open_gui.tcl
set here [file dirname [file normalize [info script]]]
if {[info exists ::env(CLARITY_VARS)]} { source $::env(CLARITY_VARS) } else { source [file join $here .. 02_geometry coax_vars.tcl] }
sigrity::open file -file $proj_file
