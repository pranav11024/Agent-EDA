import os
import unittest
import unittest.mock
import tempfile
import shutil
import time
import json

from shared.tools import (
    resolve_and_validate_path,
    read_file,
    write_file,
    list_dir,
    run_shell_async,
    check_job,
    parse_yosys_stat,
    run_yosys_synthesis,
    get_synthesis_stats,
    get_bound_tools,
    record_session_files,
    SESSION_LOG_FILENAME,
    _truncate_for_llm,
    _resolve_output_filename,
    list_available_platforms,
    list_platform_libraries,
    read_observations,
    append_observation,
    LLM_PREVIEW_CHARS,
    DEFAULT_LIBERTY,
    DEFAULT_TLEF,
    DEFAULT_LEF,
    DEFAULT_YOSYS_BIN,
    DEFAULT_OPENROAD_BIN,
    MAPLEF_TEMPLATE,
    PLATFORMS_DIR,
)

PROJECT_ROOT = os.path.abspath(os.path.dirname(__file__))

def _bin_available(path_or_name: str) -> bool:
    # DEFAULT_YOSYS_BIN/DEFAULT_OPENROAD_BIN may be an absolute path to a
    # locally built binary (not on PATH) or a bare command name -- check both
    # ways rather than shutil.which alone, which only looks at PATH.
    return os.path.exists(path_or_name) or shutil.which(path_or_name) is not None

_HAS_YOSYS = _bin_available(DEFAULT_YOSYS_BIN)
_HAS_OPENROAD = _bin_available(DEFAULT_OPENROAD_BIN)

_HAS_SYNTH_DEPS = _HAS_YOSYS and os.path.exists(DEFAULT_LIBERTY)

_HAS_LEF_MAPPING_DEPS = (
    _HAS_YOSYS
    and _HAS_OPENROAD
    and os.path.exists(DEFAULT_LIBERTY)
    and os.path.exists(DEFAULT_TLEF)
    and os.path.exists(DEFAULT_LEF)
)

class TestSharedTools(unittest.TestCase):
    def setUp(self):
        # Create a temporary work directory
        self.temp_dir = tempfile.mkdtemp()
        self.workdir = os.path.realpath(self.temp_dir)
        
    def tearDown(self):
        # Clean up temporary work directory
        shutil.rmtree(self.temp_dir)
        
    def test_path_validation(self):
        # Valid path resolution inside workdir
        valid_path = os.path.join(self.workdir, "test.txt")
        resolved = resolve_and_validate_path("test.txt", self.workdir)
        self.assertEqual(resolved, valid_path)
        
        # Valid path pointing directly to workdir
        resolved_dot = resolve_and_validate_path(".", self.workdir)
        self.assertEqual(resolved_dot, self.workdir)
        
        # Invalid path attempting directory traversal outside workdir
        with self.assertRaises(ValueError):
            resolve_and_validate_path("../outside.txt", self.workdir)
            
        # Absolute path outside workdir
        with self.assertRaises(ValueError):
            resolve_and_validate_path("/etc/passwd", self.workdir)
            
    def test_file_operations(self):
        # Test write_file
        write_res = write_file("sub/file.txt", "hello world", self.workdir)
        self.assertTrue(write_res.get("ok"))
        
        # Test read_file
        content = read_file("sub/file.txt", self.workdir)
        self.assertEqual(content, "hello world")
        
        # Test list_dir
        files = list_dir("sub", self.workdir)
        self.assertEqual(files, ["file.txt"])
        
        # Test file not found
        with self.assertRaises(FileNotFoundError):
            read_file("nonexistent.txt", self.workdir)

    def test_read_file_caps_large_files(self):
        write_file("huge.txt", "x" * (LLM_PREVIEW_CHARS * 10), self.workdir)
        content = read_file("huge.txt", self.workdir)
        self.assertLess(len(content), LLM_PREVIEW_CHARS * 10)
        self.assertIn("characters omitted", content)

    def test_async_job(self):
        # Write a script or run a simple echo command
        cwd = "."
        command = "echo 'Async job output line 1' && echo 'Async job output line 2'"
        
        # Run shell async
        job_info = run_shell_async(command, cwd, self.workdir)
        self.assertIn("job_id", job_info)
        job_id = job_info["job_id"]
        
        # Wait for the job to complete and check status
        # We loop and poll with timeout of 5s
        start_time = time.time()
        status_info = {}
        while time.time() - start_time < 5.0:
            status_info = check_job(job_id, self.workdir)
            if status_info["status"] in ["done", "failed"]:
                break
            time.sleep(0.5)
            
        self.assertEqual(status_info["status"], "done")
        self.assertIn("Async job output line 1", status_info["log_tail"])
        self.assertIn("Async job output line 2", status_info["log_tail"])
        self.assertIn("log", status_info)
        self.assertIn("Async job output line 1", status_info["log"])
        self.assertIn("Async job output line 2", status_info["log"])

    def test_parse_yosys_stat_sequential_design(self):
        example_path = os.path.join(PROJECT_ROOT, "example.txt")
        with open(example_path, "r", encoding="utf-8") as f:
            log_text = f.read()

        stats = parse_yosys_stat(log_text)
        self.assertEqual(stats["module"], "picorv32")
        self.assertEqual(stats["total_cells"], 9168)
        self.assertEqual(stats["wires"], 7446)
        self.assertEqual(stats["cell_types"]["$_DFF_P_"], 91)
        self.assertEqual(stats["cell_types"]["$_DFFE_PP_"], 1204)
        self.assertEqual(stats["dff_count"], 1565)
        self.assertEqual(stats["latch_count"], 0)
        self.assertFalse(stats["purely_combinational"])

    def test_parse_yosys_stat_combinational_design(self):
        log_text = """
2.25. Printing statistics.

=== and_gate ===

        +----------Local Count, excluding submodules.
        |
        4 wires
        4 wire bits
        3 public wires
        3 public wire bits
        3 ports
        3 port bits
        1 cells
        1   $_AND_

End of script.
"""
        stats = parse_yosys_stat(log_text)
        self.assertEqual(stats["module"], "and_gate")
        self.assertEqual(stats["total_cells"], 1)
        self.assertEqual(stats["cell_types"], {"$_AND_": 1})
        self.assertEqual(stats["dff_count"], 0)
        self.assertEqual(stats["latch_count"], 0)
        self.assertTrue(stats["purely_combinational"])

    def test_parse_yosys_stat_no_stat_block_raises(self):
        with self.assertRaises(ValueError):
            parse_yosys_stat("no stat output here")

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        result = run_yosys_synthesis("and_gate.v", "and_gate", self.workdir)

        self.assertTrue(result["success"])
        self.assertEqual(result["exit_code"], 0)
        self.assertEqual(result["stderr"], "")
        self.assertIn("stat", result["stdout"].lower())
        expected_netlist = os.path.join(self.workdir, "out", "and_gate_synth.v")
        self.assertEqual(result["output_netlist"], expected_netlist)
        self.assertTrue(os.path.exists(expected_netlist))
        self.assertIn("job_id", result)
        self.assertTrue(os.path.exists(os.path.join(PROJECT_ROOT, "jobs", f"{result['job_id']}.log")))
        # tlef_file/lef_file were not given -- no OpenROAD load step.
        self.assertIsNone(result["openroad"])

        # A successful run must also persist its file names into the shared
        # session_log.json -- the whole point being that this record doesn't
        # depend on the LLM remembering to report/save it correctly.
        log_path = os.path.join(self.workdir, SESSION_LOG_FILENAME)
        self.assertTrue(os.path.exists(log_path))
        with open(log_path) as f:
            session_log = json.load(f)
        self.assertEqual(session_log["top_module"], "and_gate")
        self.assertEqual(session_log["synthesized_netlist"], expected_netlist)
        self.assertTrue(session_log["rtl_file"].endswith("and_gate.v"))
        # liberty_file defaults to DEFAULT_LIBERTY when not passed explicitly.
        self.assertEqual(session_log["liberty_file"], DEFAULT_LIBERTY)
        self.assertNotIn("tlef_file", session_log)
        self.assertNotIn("lef_file", session_log)

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis_missing_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            run_yosys_synthesis("nonexistent.v", "top", self.workdir)

    def test_run_yosys_synthesis_missing_liberty_file_raises(self):
        with self.assertRaises(FileNotFoundError):
            run_yosys_synthesis(
                "and_gate.v", "and_gate", self.workdir,
                liberty_file="/nonexistent/path.lib"
            )

    def test_run_yosys_synthesis_missing_tlef_or_lef_raises_only_if_provided(self):
        # tlef_file/lef_file are optional -- but if given, they must be real.
        with self.assertRaises(FileNotFoundError):
            run_yosys_synthesis(
                "and_gate.v", "and_gate", self.workdir,
                tlef_file="/nonexistent/path.tlef"
            )
        with self.assertRaises(FileNotFoundError):
            run_yosys_synthesis(
                "and_gate.v", "and_gate", self.workdir,
                lef_file="/nonexistent/path.lef"
            )

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis_respects_output_name(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        result = run_yosys_synthesis("and_gate.v", "and_gate", self.workdir, output_name="my_netlist")

        expected_netlist = os.path.join(self.workdir, "out", "my_netlist.v")  # '.v' auto-added
        self.assertEqual(result["output_netlist"], expected_netlist)
        self.assertTrue(os.path.exists(expected_netlist))

    @unittest.skipUnless(_HAS_LEF_MAPPING_DEPS, "requires yosys, openroad, and sky130hd platform files")
    def test_run_yosys_synthesis_loads_into_openroad_when_tlef_and_lef_given(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        template_before = None
        with open(MAPLEF_TEMPLATE, "r", encoding="utf-8") as f:
            template_before = f.read()

        result = run_yosys_synthesis(
            "and_gate.v", "and_gate", self.workdir,
            tlef_file=DEFAULT_TLEF, lef_file=DEFAULT_LEF,
        )

        self.assertTrue(result["success"])
        self.assertIsNotNone(result["openroad"])
        self.assertTrue(result["openroad"]["success"])
        self.assertTrue(os.path.exists(result["openroad"]["script_used"]))

        rendered = open(result["openroad"]["script_used"]).read()
        self.assertIn("link_design and_gate", rendered)
        self.assertIn(DEFAULT_TLEF, rendered)
        self.assertIn(DEFAULT_LEF, rendered)
        self.assertIn(DEFAULT_LIBERTY, rendered)

        # Template must be left untouched.
        with open(MAPLEF_TEMPLATE, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), template_before)

        log_path = os.path.join(self.workdir, SESSION_LOG_FILENAME)
        with open(log_path) as f:
            session_log = json.load(f)
        self.assertEqual(session_log["liberty_file"], DEFAULT_LIBERTY)
        self.assertEqual(session_log["tlef_file"], DEFAULT_TLEF)
        self.assertEqual(session_log["lef_file"], DEFAULT_LEF)

    def test_record_session_files_merges_and_drops_none_values(self):
        record_session_files(self.workdir, rtl_file="a.v", top_module="top")
        log_path = os.path.join(self.workdir, SESSION_LOG_FILENAME)
        with open(log_path) as f:
            self.assertEqual(json.load(f), {"rtl_file": "a.v", "top_module": "top"})

        # A later call only updates the fields it passes, and a None value
        # (e.g. an artifact that didn't end up existing) never overwrites a
        # previously recorded real value.
        record_session_files(self.workdir, liberty_file="foo.lib", rtl_file=None)
        with open(log_path) as f:
            merged = json.load(f)
        self.assertEqual(merged, {"rtl_file": "a.v", "top_module": "top", "liberty_file": "foo.lib"})

    def test_resolve_output_filename(self):
        # No name given -> default used verbatim.
        self.assertEqual(_resolve_output_filename(None, "top_synth.v"), "top_synth.v")
        self.assertEqual(_resolve_output_filename("", "top_synth.v"), "top_synth.v")
        self.assertEqual(_resolve_output_filename("   ", "top_synth.v"), "top_synth.v")
        # Name given without extension -> '.v' appended.
        self.assertEqual(_resolve_output_filename("my_design", "top_synth.v"), "my_design.v")
        # Name given with extension -> respected as-is.
        self.assertEqual(_resolve_output_filename("my_design.v", "top_synth.v"), "my_design.v")
        # Directory components are stripped -- can never escape out/.
        self.assertEqual(_resolve_output_filename("../../etc/passwd", "top_synth.v"), "passwd.v")
        self.assertEqual(_resolve_output_filename("/abs/path/name", "top_synth.v"), "name.v")

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis_composes_with_get_synthesis_stats_via_job_id(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        result = run_yosys_synthesis("and_gate.v", "and_gate", self.workdir)
        self.assertTrue(result["success"])

        # Primary path: pass the short job_id, not the raw stdout text.
        stats = get_synthesis_stats(self.workdir, job_id=result["job_id"])
        self.assertEqual(stats["module"], "and_gate")
        self.assertEqual(stats["total_cells"], 1)
        self.assertEqual(stats["dff_count"], 0)
        self.assertTrue(stats["purely_combinational"])

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis_composes_with_get_synthesis_stats_via_log_text(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        result = run_yosys_synthesis("and_gate.v", "and_gate", self.workdir)
        self.assertTrue(result["success"])

        # Fallback path: raw text still works too.
        stats = get_synthesis_stats(self.workdir, log_text=result["stdout"])
        self.assertEqual(stats["module"], "and_gate")
        self.assertEqual(stats["total_cells"], 1)
        self.assertEqual(stats["dff_count"], 0)
        self.assertTrue(stats["purely_combinational"])

    def test_get_synthesis_stats_requires_exactly_one_source(self):
        with self.assertRaises(ValueError):
            get_synthesis_stats(self.workdir)
        with self.assertRaises(ValueError):
            get_synthesis_stats(self.workdir, job_id="x", log_text="y")

    def test_truncate_for_llm_leaves_short_text_untouched(self):
        text = "short output\n" * 5
        self.assertEqual(_truncate_for_llm(text), text)

    def test_truncate_for_llm_caps_long_text(self):
        text = "x" * (LLM_PREVIEW_CHARS * 10)
        result = _truncate_for_llm(text)
        self.assertLess(len(result), len(text))
        self.assertIn("characters omitted", result)
        # The tail (most recent / most relevant output) is preserved verbatim.
        self.assertTrue(result.endswith("x" * 100))

    @unittest.skipUnless(_HAS_SYNTH_DEPS, "yosys binary or sky130hd liberty not available")
    def test_run_yosys_synthesis_truncates_large_stdout_but_keeps_full_log_on_disk(self):
        and_gate_src = os.path.join(PROJECT_ROOT, "testcases", "and_gate.v")
        shutil.copy2(and_gate_src, os.path.join(self.workdir, "and_gate.v"))

        result = run_yosys_synthesis("and_gate.v", "and_gate", self.workdir)
        # and_gate's real output is small, so this just proves the returned
        # 'stdout' is never larger than the cap (regardless of design size),
        # while the on-disk log always has the untruncated content.
        self.assertLessEqual(len(result["stdout"]), LLM_PREVIEW_CHARS + 300)
        log_path = os.path.join(PROJECT_ROOT, "jobs", f"{result['job_id']}.log")
        with open(log_path) as f:
            full_log = f.read()
        self.assertGreaterEqual(len(full_log), len(result["stdout"]) - 300)

    def test_parse_yosys_stat_liberty_mapped_design(self):
        # Synthetic 'stat -liberty' block: scientific-notation area column, and
        # cell names with no '$' prefix (sky130_fd_sc_hd__... naming). Includes
        # a delay cell (dlygate*) to confirm it's NOT misclassified as a latch
        # just because it starts with "dl".
        log_text = """
7. Printing statistics.

=== picorv32 ===

        +----------Local Count, excluding submodules.
        |        +-Local Area, excluding submodules.
        |        |
    14537        - wires
    16987        - wire bits
     6691 7.57E+04 cells
       19   166.41   sky130_fd_sc_hd__a2111oi_0
     1204   210.94   sky130_fd_sc_hd__dfxtp_1
       36    12.51   sky130_fd_sc_hd__sdfxtp_2
        4     8.42   sky130_fd_sc_hd__edfxtp_1
        2     4.20   sky130_fd_sc_hd__dlxtp_1
        1     1.00   sky130_fd_sc_hd__dlygate4sd1_1

   Chip area for module '\\picorv32': 75700.000000

End of script.
"""
        stats = parse_yosys_stat(log_text)
        self.assertEqual(stats["total_cells"], 6691)
        self.assertEqual(stats["cell_types"]["sky130_fd_sc_hd__dfxtp_1"], 1204)
        # dff_count: dfxtp + sdfxtp + edfxtp, but NOT the dly* delay cell
        self.assertEqual(stats["dff_count"], 1204 + 36 + 4)
        self.assertEqual(stats["latch_count"], 2)
        self.assertFalse(stats["purely_combinational"])

    @unittest.skipUnless(os.path.isdir(PLATFORMS_DIR), "OpenROAD-flow-scripts platforms dir not present")
    def test_list_available_platforms_includes_sky130hd(self):
        platforms = list_available_platforms()
        self.assertIn("sky130hd", platforms)
        self.assertNotIn("common", platforms)  # shared support dir, not a platform

    def test_list_available_platforms_missing_root_returns_empty(self):
        with unittest.mock.patch("shared.tools.PLATFORMS_DIR", "/nonexistent/platforms/dir"):
            self.assertEqual(list_available_platforms(), [])

    @unittest.skipUnless(os.path.isdir(PLATFORMS_DIR), "OpenROAD-flow-scripts platforms dir not present")
    def test_list_platform_libraries_sky130hd_finds_tlef_and_lib(self):
        result = list_platform_libraries("sky130hd")
        self.assertEqual(result["platform"], "sky130hd")
        self.assertTrue(any(p.endswith(".tlef") for p in result["tlef_files"]))
        self.assertTrue(any(p.endswith(".lib") for p in result["liberty_files"]))
        self.assertTrue(any("merged" in p.lower() for p in result["lef_files"]))

    def test_list_platform_libraries_unknown_platform_raises_with_suggestions(self):
        with self.assertRaises(FileNotFoundError) as ctx:
            list_platform_libraries("not_a_real_platform")
        self.assertIn("not_a_real_platform", str(ctx.exception))

    def test_append_and_read_observations_round_trip(self):
        agent_dir = os.path.join(self.workdir, "fake_agent_dir")
        self.assertEqual(read_observations(agent_dir), "(no observations recorded yet)")

        result = append_observation("First lesson: X failed because Y, fixed by Z.", agent_dir)
        self.assertTrue(result["ok"])
        self.assertTrue(os.path.exists(result["path"]))

        content = read_observations(agent_dir)
        self.assertIn("First lesson: X failed because Y, fixed by Z.", content)

        # True append -- a second entry doesn't clobber the first.
        append_observation("Second lesson.", agent_dir)
        content = read_observations(agent_dir)
        self.assertIn("First lesson", content)
        self.assertIn("Second lesson", content)

    def test_get_bound_tools_includes_observation_tools_only_with_agent_dir(self):
        tools_without = get_bound_tools(self.workdir)
        self.assertNotIn("read_observations", tools_without)
        self.assertNotIn("append_observation", tools_without)

        tools_with = get_bound_tools(self.workdir, agent_dir=self.workdir)
        self.assertIn("read_observations", tools_with)
        self.assertIn("append_observation", tools_with)
        self.assertIn("list_available_platforms", tools_with)
        self.assertIn("list_platform_libraries", tools_with)

if __name__ == "__main__":
    unittest.main()
