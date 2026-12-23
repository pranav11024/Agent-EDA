
## 2026-07-29 UTC
generate_gds's klayout invocation (def2stream.py) failed with "Duplicate MACRO name:
sky130_ef_sc_hd__decap_12 ... in Layout.read" against a real completed sky130hd session
(simple_ram, sessions/232385ed-4554-4224-b5f0-0edc0d8b9caa). ROOT CAUSE (confirmed by
manual reproduction): out_dir contained TWO .lef files with overlapping cell definitions
-- 'merged.lef' (the correctly-named copy) AND a stray 'sky130_fd_sc_hd_merged.lef' left
over from an earlier test run of an older version of this tool (before it copied under the
fixed 'merged.lef' name). KLayout's strict LEFDEF reader (the one def2stream.py always
uses) evidently reads other .lef files present in the working directory beyond just the
one named in the platform's .lyt config, so the second copy's cells looked like real
duplicates. Confirmed by removing the stray extra .lef file -- the exact same klayout
command then succeeded end-to-end ("[INFO] All LEF cells have matching GDS/OAS cells",
"[INFO] No orphan cells in the final layout"). This was NOT a KLayout version
incompatibility (an earlier note here incorrectly concluded that, based on debugging that
was itself run from the same contaminated directory -- corrected now). Fix applied:
generate_gds now deletes any *.lef file in out_dir other than the merged.lef it's about to
write, right before copying the session's LEF in, so a stray leftover file can't
resurface this failure. If this signature appears again, check out_dir for extra .lef
files first.

## 2026-07-29 UTC (later same day)
Real end-to-end run via the actual GUI (master_agent -> klayout_agent, fresh conversation,
no prior synth/openroad history) failed with "Unable to open file: <workdir-ROOT>/merged.lef"
even though generate_gds had already been fixed to copy merged.lef correctly. ROOT CAUSE:
master_agent's file_paths copy mechanism (_augment_task_with_files in master_agent/
session.py) copies referenced files into workdir ROOT, NOT workdir/out/ -- so when the user
pointed klayout_agent at an existing routed.def via file_paths, it landed at
<workdir>/routed.def, and the sub-agent correctly passed in_def="routed.def" (relative) to
generate_gds. But generate_gds unconditionally copied merged.lef into out_dir
(workdir/out/) and ran klayout with cwd=out_dir -- a DIFFERENT directory than where in_def
actually lived. Confirmed live: KLayout resolves the platform .lyt's 'merged.lef' reference
relative to in_def's OWN directory, not the process cwd (my earlier test happened not to
reveal this because in that case in_def already lived inside out_dir). Fixed: generate_gds
now computes def_dir = dirname(realpath(in_def)) and copies/cleans .lef files there instead
of hardcoding out_dir, and runs klayout with cwd=def_dir. chip.gds itself still always
lands in workdir/out/ (an absolute path passed to -rd out_file, so it's independent of
cwd). Also fixed a related bug this same run surfaced: the in_def existence check ran on
the raw relative string BEFORE resolving it against workdir, so os.path.exists checked the
wrong base directory (whatever this Python process's own cwd happened to be) -- resolution
now happens before the existence check so both always agree. Lesson: never assume in_def
lives in or near workdir/out/ -- it can be anywhere (a master-copied file lands at workdir
root), so always derive the LEF-copy/cwd location from in_def's real path, never from
workdir/out/ directly.
