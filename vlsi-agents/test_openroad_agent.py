import os
import sys
import json
import shutil
import tempfile
import unittest
import unittest.mock
import uuid
from unittest.mock import patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agents.openroad_agent import run
from agents.openroad_agent.agent import build as build_openroad_agent, DESCRIPTION, MAX_TURNS
from agents.openroad_agent.tools import (
    _load_state,
    _save_state,
    _preamble,
    _get_stage_checkpoint,
    _save_stage_checkpoint,
    _render_sdc_for_top_module,
    _STAGE_JOBS,
    check_stage_job,
    get_bound_tools,
    load_design,
    run_floorplan,
    run_power_planning,
    run_routing,
    STAGE_ORDER,
    TOOL_SCHEMAS,
    DEFAULT_SDC,
    DEFAULT_PDN_CONFIG,
    DEFAULT_RCX_RULES,
    DEFAULT_SETRC,
    DEFAULT_TAP_CELL_MASTER,
    DEFAULT_TIE_CELL_MASTER,
    DEFAULT_TIE_SEPARATION,
    DEFAULT_SITE,
)
from shared.tools import DEFAULT_OPENROAD_BIN

_HAS_OPENROAD = os.path.exists(DEFAULT_OPENROAD_BIN) or shutil.which(DEFAULT_OPENROAD_BIN) is not None


class _FakeProc:
    """A finished (or never-really-started) process for stage-job tests --
    .poll() returns the given exit code immediately, so check_stage_job's
    long-poll loop finalizes on its very first check instead of actually
    waiting."""
    def __init__(self, returncode):
        self.returncode = returncode

    def poll(self):
        return self.returncode


def _install_fake_launch(captured=None, returncode=0, log_content=""):
    """
    Patches agents.openroad_agent.tools._launch_openroad_script with a fake
    that captures the generated script text (if a dict is given), writes
    log_content to a real temp file standing in for jobs/<job_id>.log, and
    registers a fake finished process in _STAGE_JOBS -- mirroring exactly
    what the real function does, minus actually spawning `openroad`. The
    real stage function (run_floorplan/run_power_planning/run_routing/...)
    still runs unmodified and sets _STAGE_JOBS[job_id]['finalize'] itself
    right after this returns, so check_stage_job(job_id, workdir) can be
    called afterward to exercise the real finalize logic.
    """
    def _fake_launch(script_text, workdir, script_name, stage):
        if captured is not None:
            captured["script"] = script_text
        job_id = str(uuid.uuid4())
        log_path = os.path.join(tempfile.gettempdir(), f"{job_id}.log")
        with open(log_path, "w", encoding="utf-8") as f:
            f.write(log_content)
        script_used = os.path.join(workdir, "out", script_name)
        _STAGE_JOBS[job_id] = {
            "proc": _FakeProc(returncode),
            "log_file": open(log_path, "a", encoding="utf-8"),
            "log_path": log_path,
            "script_used": script_used,
            "stage": stage,
            "finalize": None,
            "result": None,
        }
        return {"job_id": job_id, "script_used": script_used}

    return patch("agents.openroad_agent.tools._launch_openroad_script", side_effect=_fake_launch)


class TestOpenroadAgentState(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.workdir = os.path.realpath(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_load_state_before_load_design_raises(self):
        with self.assertRaises(ValueError):
            _load_state(self.workdir)

    def test_save_and_load_state_round_trip(self):
        _save_state(self.workdir, checkpoint="/tmp/1_load.odb", top_module="top",
                    liberty_file="/x.lib", sdc_file="/x.sdc", stage="load_design")
        state = _load_state(self.workdir)
        self.assertEqual(state["checkpoint"], "/tmp/1_load.odb")
        self.assertEqual(state["top_module"], "top")
        self.assertEqual(state["stage"], "load_design")

    def test_save_state_merges_rather_than_overwrites(self):
        _save_state(self.workdir, checkpoint="/tmp/1_load.odb", top_module="top",
                    liberty_file="/x.lib", sdc_file="/x.sdc", stage="load_design")
        _save_state(self.workdir, checkpoint="/tmp/2_floorplan.odb", stage="run_floorplan")
        state = _load_state(self.workdir)
        # New fields updated...
        self.assertEqual(state["checkpoint"], "/tmp/2_floorplan.odb")
        self.assertEqual(state["stage"], "run_floorplan")
        # ...but earlier fields preserved.
        self.assertEqual(state["top_module"], "top")
        self.assertEqual(state["liberty_file"], "/x.lib")

    def test_stage_function_before_load_design_raises_with_clear_message(self):
        with self.assertRaises(ValueError) as ctx:
            run_floorplan(self.workdir, die_area="0 0 1000 1000", core_area="50 50 950 950")
        self.assertIn("load_design", str(ctx.exception))


class TestOpenroadAgentScriptGeneration(unittest.TestCase):
    def test_preamble_includes_liberty_db_sdc(self):
        script = _preamble("/x.lib", "/y.odb", "/z.sdc")
        self.assertIn("read_liberty /x.lib", script)
        self.assertIn("read_db /y.odb", script)
        self.assertIn("read_sdc /z.sdc", script)

    def test_power_planning_omits_endcap_master_by_default(self):
        # Mirrors the real sky130hd production tapcell.tcl, which passes only
        # -distance/-tapcell_master and never -endcap_master.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_floorplan": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            captured = {}

            with _install_fake_launch(captured, returncode=1):
                run_power_planning(workdir)

            self.assertIn(f"tapcell -distance {14} -tapcell_master {DEFAULT_TAP_CELL_MASTER}", captured["script"])
            self.assertNotIn("-endcap_master", captured["script"])

    def test_power_planning_includes_endcap_master_when_given(self):
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_floorplan": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            captured = {}

            with _install_fake_launch(captured, returncode=1):
                run_power_planning(workdir, endcap_master="sky130_fd_sc_hd__decap_3")

            self.assertIn("-endcap_master sky130_fd_sc_hd__decap_3", captured["script"])

    def test_floorplan_includes_repair_tie_fanout(self):
        # Without this, a raw Yosys/ABC tie-low/tie-high net can later make
        # run_routing's detailed_route fail (DRT-0305, "not routable by
        # TritonRoute") -- confirmed live on darkrisc.v.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"load_design": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            captured = {}

            with _install_fake_launch(captured, returncode=1):
                run_floorplan(workdir, die_area="0 0 100 100", core_area="10 10 90 90")

            self.assertIn(f"get_lib_cell {DEFAULT_TIE_CELL_MASTER}", captured["script"])
            self.assertIn(f"repair_tie_fanout -separation {DEFAULT_TIE_SEPARATION}", captured["script"])
            self.assertIn(f"{DEFAULT_TIE_CELL_MASTER}/LO", captured["script"])
            self.assertIn(f"{DEFAULT_TIE_CELL_MASTER}/HI", captured["script"])

    def test_stage_tools_return_job_id_immediately_without_blocking(self):
        # The core contract of the async rework: calling a stage tool must
        # NOT block for the real openroad run -- it hands back a job_id/
        # status:'running' right away, before any finalize/checkpoint work
        # happens. Real success/checkpoint fields only appear later, from
        # check_stage_job.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"load_design": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")

            with _install_fake_launch(returncode=0):
                result = run_floorplan(workdir, die_area="0 0 100 100", core_area="10 10 90 90")

            self.assertEqual(result["status"], "running")
            self.assertIn("job_id", result)
            self.assertNotIn("success", result)
            self.assertNotIn("checkpoint", result)

    def test_routing_wraps_repair_antennas_and_both_detailed_route_passes_in_catch(self):
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_clock_tree": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            captured = {}

            with _install_fake_launch(captured, returncode=0, log_content="clean run, no warnings"):
                run_routing(workdir)

            # No check_antennas call in this version -- repair_antennas replaces it.
            self.assertNotIn("check_antennas", captured["script"])
            self.assertIn("catch {repair_antennas}", captured["script"])
            self.assertIn("catch {detailed_route -output_drc", captured["script"])
            # Second detailed_route pass is bare (no -output_drc), run after
            # repair_antennas -- intentionally run twice.
            self.assertIn("catch {detailed_route}", captured["script"])
            self.assertIn("estimate_parasitics -global_routing -spef_file", captured["script"])
            # repair_antennas must come after the first detailed_route and
            # before the second, per the specified sequence.
            first_dr_idx = captured["script"].index("detailed_route -output_drc")
            repair_idx = captured["script"].index("repair_antennas")
            second_dr_idx = captured["script"].rindex("catch {detailed_route}")
            self.assertLess(first_dr_idx, repair_idx)
            self.assertLess(repair_idx, second_dr_idx)

    def test_routing_reports_final_detailed_route_failure_honestly(self):
        # Simulates a real scenario: global_route and the first detailed_route
        # pass succeed, but the SECOND detailed_route pass (after
        # repair_antennas) fails. run_routing must report this as
        # success=False with global_route_ok=True but detailed_route_ok=False
        # (the second/final pass is what 'detailed_route_ok' means), not
        # silently claim success just because the openroad process itself
        # exited 0.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_clock_tree": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            out_dir = os.path.join(workdir, "out")
            os.makedirs(out_dir, exist_ok=True)
            # write_def still "ran" in this simulated partial-failure case --
            # detailed_route_2's failure is caught, so the script keeps going
            # (write_def/estimate_parasitics/write_db all still execute).
            open(os.path.join(out_dir, "routed.def"), "w").close()

            log_content = (
                "MARKER global_route OK\n"
                "MARKER detailed_route_1 OK\n"
                "MARKER repair_antennas OK\n"
                "[ERROR DRT-0305] Net zero_ of signal type GROUND is not routable by TritonRoute.\n"
                "MARKER detailed_route_2 FAILED: DRT-0305\n"
                "MARKER estimate_parasitics OK\n"
            )
            with _install_fake_launch(returncode=0, log_content=log_content):
                launched = run_routing(workdir)

            result = check_stage_job(launched["job_id"], workdir)

            self.assertFalse(result["success"])
            self.assertTrue(result["global_route_ok"])
            self.assertTrue(result["detailed_route_first_pass_ok"])
            self.assertTrue(result["repair_antennas_ok"])
            self.assertFalse(result["detailed_route_ok"])
            # spef_file only set when overall success is True.
            self.assertIsNone(result["spef_file"])
            # routed_def still reported (write_def did run) -- but success=False
            # makes clear it doesn't represent complete detailed-route geometry.
            self.assertIsNotNone(result["routed_def"])
            self.assertEqual(result["status"], "failed")

    def test_routing_reports_global_route_failure_as_not_reached_downstream(self):
        # global_route fails hard (GRT-0183 heap underflow, uncaught),
        # aborting the script before detailed_route/repair_antennas ever run.
        # Their "ok" status must be False (never reached), not True just
        # because no FAILED marker for them exists -- absence of a FAILED
        # marker is not the same as an observed OK one.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_clock_tree": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")

            log_content = (
                "[ERROR GRT-0183] Net foo: heap underflow during 3D maze routing.\n"
                "Error: 6_routing.tcl, 7 GRT-0183\n"
            )
            with _install_fake_launch(returncode=1, log_content=log_content):
                launched = run_routing(workdir)

            result = check_stage_job(launched["job_id"], workdir)

            self.assertFalse(result["success"])
            self.assertFalse(result["global_route_ok"])
            self.assertFalse(result["detailed_route_first_pass_ok"])
            self.assertFalse(result["repair_antennas_ok"])
            self.assertFalse(result["detailed_route_ok"])
            self.assertFalse(result["estimate_parasitics_ok"])
            self.assertIsNone(result["spef_file"])

    def test_routing_success_produces_spef_via_estimate_parasitics(self):
        # The new behavior folded into run_routing: on a clean run it also
        # writes design.spef itself (estimate_parasitics -global_routing
        # -spef_file), so callers get both routed_def and spef_file from this
        # one stage without a separate extract_parasitics call.
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"run_clock_tree": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")
            out_dir = os.path.join(workdir, "out")
            os.makedirs(out_dir, exist_ok=True)
            open(os.path.join(out_dir, "routed.def"), "w").close()
            open(os.path.join(out_dir, "design.spef"), "w").close()
            open(os.path.join(out_dir, "6_routing.odb"), "w").close()

            log_content = (
                "MARKER global_route OK\n"
                "MARKER detailed_route_1 OK\n"
                "MARKER repair_antennas OK\n"
                "MARKER detailed_route_2 OK\n"
                "MARKER estimate_parasitics OK\n"
            )
            with _install_fake_launch(returncode=0, log_content=log_content):
                launched = run_routing(workdir)

            result = check_stage_job(launched["job_id"], workdir)

            self.assertTrue(result["success"])
            self.assertTrue(result["estimate_parasitics_ok"])
            self.assertIsNotNone(result["spef_file"])
            state = _load_state(workdir)
            self.assertEqual(state["spef_file"], result["spef_file"])

    def test_check_stage_job_caches_finalized_result(self):
        with tempfile.TemporaryDirectory() as workdir:
            _save_state(workdir, checkpoints={"load_design": "/x.odb"}, liberty_file="/x.lib", sdc_file="/x.sdc")

            with _install_fake_launch(returncode=0):
                launched = run_floorplan(workdir, die_area="0 0 100 100", core_area="10 10 90 90")

            first = check_stage_job(launched["job_id"], workdir)
            second = check_stage_job(launched["job_id"], workdir)
            self.assertEqual(first, second)
            self.assertEqual(first["status"], "done")

    def test_check_stage_job_unknown_id_raises(self):
        with tempfile.TemporaryDirectory() as workdir:
            with self.assertRaises(ValueError):
                check_stage_job("nonexistent-job-id", workdir)


class TestPerStageCheckpoints(unittest.TestCase):
    """
    Regression coverage for a real, serious bug: with a single "latest
    checkpoint" pointer, retrying an earlier stage (e.g. run_floorplan with a
    bigger die area after run_routing failed) re-read the LATEST checkpoint
    -- which by then was the fully placed-and-routed database from the
    failed attempt -- and re-applied initialize_floorplan on top of it. That
    corrupted OpenROAD's internal state badly enough to segfault
    (exit_code -11) on the next run_clock_tree call. Each stage must always
    read its own fixed predecessor's checkpoint, never whichever checkpoint
    happens to be newest.
    """

    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.workdir = os.path.realpath(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def test_get_stage_checkpoint_raises_clear_error_when_missing(self):
        with self.assertRaises(ValueError) as ctx:
            _get_stage_checkpoint({"checkpoints": {}}, "run_floorplan")
        self.assertIn("run_floorplan", str(ctx.exception))

    def test_save_stage_checkpoint_invalidates_downstream_stages(self):
        # Simulate a design that progressed all the way through run_routing.
        # load_design seeds the state file (mirrors what the real function
        # does directly via _save_state, not _save_stage_checkpoint, which --
        # like every real stage function -- assumes _load_state already
        # succeeded once before it's called).
        _save_state(self.workdir, checkpoints={"load_design": "/1_load.odb"}, stage="load_design")
        for stage, path in [
            ("run_floorplan", "/2_floorplan.odb"),
            ("run_power_planning", "/3_power.odb"),
            ("run_placement", "/4_placement.odb"),
            ("run_clock_tree", "/5_cts.odb"),
            ("run_routing", "/6_routing.odb"),
        ]:
            _save_stage_checkpoint(self.workdir, stage, path)

        state_before = _load_state(self.workdir)
        self.assertEqual(set(state_before["checkpoints"]), set(STAGE_ORDER[:6]))

        # ...then run_floorplan is retried with different parameters (e.g. a
        # bigger die area). Everything from run_power_planning onward must be
        # invalidated -- it was computed against the OLD floorplan.
        _save_stage_checkpoint(self.workdir, "run_floorplan", "/2_floorplan_retry.odb")

        state_after = _load_state(self.workdir)
        self.assertEqual(state_after["checkpoints"]["load_design"], "/1_load.odb")
        self.assertEqual(state_after["checkpoints"]["run_floorplan"], "/2_floorplan_retry.odb")
        for stale_stage in ("run_power_planning", "run_placement", "run_clock_tree", "run_routing"):
            self.assertNotIn(stale_stage, state_after["checkpoints"])

    def test_retrying_floorplan_reads_from_load_design_not_a_later_stage(self):
        # The actual bug scenario, driven through the real functions rather
        # than the state helpers directly.
        _save_state(self.workdir, checkpoints={"load_design": "/1_load.odb"},
                    liberty_file="/x.lib", sdc_file="/x.sdc", stage="load_design")
        # Fast-forward state as if the pipeline had already reached run_routing.
        for stage, path in [
            ("run_floorplan", "/2_floorplan_first_attempt.odb"),
            ("run_power_planning", "/3_power.odb"),
            ("run_placement", "/4_placement.odb"),
            ("run_clock_tree", "/5_cts.odb"),
            ("run_routing", "/6_routing_failed_attempt.odb"),
        ]:
            _save_stage_checkpoint(self.workdir, stage, path)

        captured = {}

        with _install_fake_launch(captured, returncode=0):
            launched = run_floorplan(self.workdir, die_area="0 0 1200 1200", core_area="100 100 1100 1100")

        # Must read from load_design's checkpoint -- NOT the stale, already
        # fully-routed 6_routing checkpoint from the failed attempt.
        self.assertIn("read_db /1_load.odb", captured["script"])
        self.assertNotIn("read_db /6_routing_failed_attempt.odb", captured["script"])

        # Checkpoint invalidation happens in run_floorplan's finalize, which
        # only runs once check_stage_job observes the job has finished.
        check_stage_job(launched["job_id"], self.workdir)

        # And run_power_planning, called next, must now pick up the NEW
        # floorplan checkpoint -- not the stale one from before the retry.
        state = _load_state(self.workdir)
        self.assertNotIn("run_power_planning", state["checkpoints"])  # invalidated
        with _install_fake_launch(captured, returncode=0):
            run_power_planning(self.workdir)
        self.assertIn("2_floorplan.odb", captured["script"])  # the freshly-written retry checkpoint
        self.assertNotIn("2_floorplan_first_attempt.odb", captured["script"])


class TestSdcTopModuleRewrite(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.mkdtemp()
        self.workdir = os.path.realpath(self.temp_dir)

    def tearDown(self):
        shutil.rmtree(self.temp_dir)

    def _write_sdc(self, content):
        path = os.path.join(self.workdir, "in.sdc")
        with open(path, "w") as f:
            f.write(content)
        return path

    def test_rewrites_existing_current_design_line(self):
        sdc = self._write_sdc("current_design gcd\n\nset clk_name core_clock\n")
        rendered = _render_sdc_for_top_module(sdc, "my_top", self.workdir)
        with open(rendered) as f:
            content = f.read()
        self.assertIn("current_design my_top", content)
        self.assertNotIn("current_design gcd", content)
        self.assertIn("set clk_name core_clock", content)

    def test_does_not_mutate_source_sdc(self):
        sdc = self._write_sdc("current_design gcd\n")
        _render_sdc_for_top_module(sdc, "my_top", self.workdir)
        with open(sdc) as f:
            self.assertEqual(f.read(), "current_design gcd\n")

    def test_inserts_current_design_line_if_missing(self):
        sdc = self._write_sdc("set clk_name core_clock\n")
        rendered = _render_sdc_for_top_module(sdc, "my_top", self.workdir)
        with open(rendered) as f:
            content = f.read()
        self.assertTrue(content.startswith("current_design my_top"))

    def test_project_default_sdc_gets_rewritten_for_arbitrary_top_module(self):
        if not os.path.exists(DEFAULT_SDC):
            self.skipTest("project constraints.sdc not present")
        rendered = _render_sdc_for_top_module(DEFAULT_SDC, "some_other_design", self.workdir)
        with open(rendered) as f:
            content = f.read()
        self.assertIn("current_design some_other_design", content)
        with open(DEFAULT_SDC) as f:
            self.assertIn("current_design gcd", f.read())


class TestOpenroadBinResolution(unittest.TestCase):
    def test_default_openroad_bin_resolves_to_something(self):
        # Either the locally built standalone OpenROAD checkout, an
        # OPENROAD_BIN override, or the bare command name as a last resort --
        # never empty.
        self.assertTrue(DEFAULT_OPENROAD_BIN)

    def test_local_build_preferred_when_present(self):
        local_build = os.path.expanduser("~/Desktop/Projects2/OpenROAD/build/bin/openroad")
        if os.path.exists(local_build):
            self.assertEqual(DEFAULT_OPENROAD_BIN, local_build)


class TestOpenroadAgentDefaults(unittest.TestCase):
    @unittest.skipUnless(os.path.exists(DEFAULT_SDC), "project constraints.sdc not present")
    def test_default_sdc_exists_and_defines_core_clock(self):
        with open(DEFAULT_SDC) as f:
            content = f.read()
        self.assertIn("core_clock", content)

    @unittest.skipUnless(os.path.isdir(os.path.dirname(DEFAULT_PDN_CONFIG)), "sky130hd platform dir not present")
    def test_default_pdn_config_and_rcx_rules_exist(self):
        self.assertTrue(os.path.exists(DEFAULT_PDN_CONFIG))
        self.assertTrue(os.path.exists(DEFAULT_RCX_RULES))
        self.assertTrue(os.path.exists(DEFAULT_SETRC))

    def test_site_default_matches_sky130hd_real_value(self):
        self.assertEqual(DEFAULT_SITE, "unithd")


class TestOpenroadAgentBuild(unittest.TestCase):
    def test_build_returns_expected_shape(self):
        with tempfile.TemporaryDirectory() as workdir:
            system_prompt, model, tools, tool_schemas = build_openroad_agent(workdir)
            self.assertIn("OpenROAD place-and-route agent", system_prompt)
            self.assertTrue(model)
            self.assertEqual(tool_schemas, TOOL_SCHEMAS)
            for name in ("load_design", "run_floorplan", "run_power_planning", "run_placement",
                         "run_clock_tree", "run_routing", "extract_parasitics", "generate_reports",
                         "check_stage_job", "list_available_platforms", "list_platform_libraries"):
                self.assertIn(name, tools)

    def test_description_mentions_place_and_route(self):
        self.assertIn("place-and-route", DESCRIPTION.lower())

    def test_system_prompt_requires_report_before_next_step_question(self):
        # Same regression class as synth_agent's equivalent test: a response
        # must never be JUST the next-step question with no stage
        # results/paths/numbers, no matter how obvious the next step seems.
        with tempfile.TemporaryDirectory() as workdir:
            system_prompt, _, _, _ = build_openroad_agent(workdir)
        self.assertIn("never send the second part (the question) without the first", system_prompt)
        part1_idx = system_prompt.index("PART 1")
        part2_idx = system_prompt.index("PART 2")
        self.assertLess(part1_idx, part2_idx)

    def test_get_bound_tools_includes_observation_tools_only_with_agent_dir(self):
        with tempfile.TemporaryDirectory() as workdir:
            tools_without = get_bound_tools(workdir)
            self.assertNotIn("read_observations", tools_without)

            tools_with = get_bound_tools(workdir, agent_dir=workdir)
            self.assertIn("read_observations", tools_with)
            self.assertIn("append_observation", tools_with)


class TestOpenroadAgentCLI(unittest.TestCase):
    def setUp(self):
        self.work_dir_to_clean = os.path.join(SCRIPT_DIR, "agents", "openroad_agent", "work", "test_pnr")

    def tearDown(self):
        if os.path.exists(self.work_dir_to_clean):
            shutil.rmtree(self.work_dir_to_clean)

    @patch("agents.openroad_agent.run.run_agent")
    def test_cli_execution(self, mock_run_agent):
        mock_run_agent.return_value = {
            "final_text": "WNS: 0.0\nTNS: 0.0\nStatus: pass",
            "transcript": []
        }

        test_args = ["run.py", "test_pnr", "nonexistent_mapped.v", "top", "--task", ""]
        with patch.object(sys, "argv", test_args):
            with patch("builtins.print"):
                run.main()

                mock_run_agent.assert_called_once()
                call_args, call_kwargs = mock_run_agent.call_args

                user_msg = call_kwargs["user_message"]
                self.assertIn("test_pnr", user_msg)
                self.assertIn("nonexistent_mapped.v", user_msg)
                self.assertIn("top", user_msg)

                self.assertIn("OpenROAD place-and-route agent", call_kwargs["system_prompt"])
                self.assertEqual(call_kwargs["max_turns"], MAX_TURNS)


if __name__ == "__main__":
    unittest.main()
