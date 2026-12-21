# Coax parameters (mm, S/m, Hz) shared by clarity3d_coax_build.tcl (02_geometry),
# clarity3d_solve.tcl (04_solve) and clarity3d_open_gui.tcl (06_capture). This is the only
# copy; the other two scripts source it from ../02_geometry/ (or from $env(CLARITY_VARS)).
# Example values: a 50 Ohm PTFE coax (inner radius 0.30 mm, outer 1.0018 mm, 10 mm long).
# Paths: the caller fills them (simulation root, scratch dir) either by editing
# the placeholders below or through $env(CLARITY_PROJ_FILE) and $env(CLARITY_SCRATCH_DIR).
set r_in 0.30
set r_out 1.0018
set t_sh 0.10
set l_line 10.0
set er_d 2.1
set tand_d 0
set sig_cu 5.80046e7
set mat_cond {Cu_sim}
set mat_diel {PTFE_sim}
set metal_type 2      ;# 0 PEC, 1 metal inside, 2 skin impedance, 3 auto fitting, 4 DC thickness (default)
set delta_s 0.002
set min_conv 2
set max_pass 20
set f_adapt 1e+10
set f_start 1e+07
set f_stop 1e+10
set f_step 1e+07
set n_cpus 8
set proj_file {<local_sim_root>/<study_folder>/cadence_clarity3d/<study>_clarity3d.3dem}
set scratch_dir {<scratch_dir>}
if {[info exists ::env(CLARITY_PROJ_FILE)]} { set proj_file $::env(CLARITY_PROJ_FILE) }
if {[info exists ::env(CLARITY_SCRATCH_DIR)]} { set scratch_dir $::env(CLARITY_SCRATCH_DIR) }
set report_file [file join $scratch_dir build_report.txt]
set solve_report_file [file join $scratch_dir solve_report.txt]
set exit_after 1
