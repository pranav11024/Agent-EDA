import os
import sys
import tempfile
import unittest
import shutil
from unittest.mock import patch

# Add project root to sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from agents.synth_agent import run
from agents.synth_agent.agent import build as build_synth_agent

class TestSynthAgent(unittest.TestCase):
    def setUp(self):
        # We will clean up any work directory created during test
        self.work_dir_to_clean = os.path.join(SCRIPT_DIR, "agents", "synth_agent", "work", "test_counter")
        
    def tearDown(self):
        # Clean up test workdir if created
        if os.path.exists(self.work_dir_to_clean):
            shutil.rmtree(self.work_dir_to_clean)

    @patch("agents.synth_agent.run.run_agent")
    def test_cli_execution(self, mock_run_agent):
        # Configure run_agent mock
        mock_run_agent.return_value = {
            "final_text": "Cell count: 10\nArea estimate: 100\nLint warnings: 0\nStatus: pass",
            "transcript": []
        }
        
        # Mock sys.argv with non-existent verilog path so copy is skipped but run continues.
        # --task "" is passed explicitly so main() doesn't fall back to interactive input().
        test_args = ["run.py", "test_counter", "nonexistent_counter.v", "counter_top", "--task", ""]
        with patch.object(sys, "argv", test_args):
            # Patch print to avoid polluting terminal and capture output
            with patch("builtins.print") as mock_print:
                run.main()
                
                # Check that run_agent was called with correct arguments
                mock_run_agent.assert_called_once()
                call_args, call_kwargs = mock_run_agent.call_args
                
                # Verify that top module and verilog are in user_message
                user_msg = call_kwargs["user_message"]
                self.assertIn("test_counter", user_msg)
                self.assertIn("nonexistent_counter.v", user_msg)
                self.assertIn("counter_top", user_msg)
                
                # Check system prompt loading
                self.assertIn("You are a synthesis agent", call_kwargs["system_prompt"])
                
                # Check that final report was printed
                mock_print.assert_any_call("Cell count: 10\nArea estimate: 100\nLint warnings: 0\nStatus: pass")

    def test_system_prompt_requires_concrete_file_list_when_asking_about_library(self):
        # Regression guard for a real observed bug: the library question shown
        # to the user was a vague "which library? (e.g. sky130, asic)" with no
        # actual resolved file names -- not useful, and "asic" isn't even a
        # real platform. This doesn't test LLM compliance, just that the
        # instruction to resolve and show concrete lib/tlef/lef paths (even
        # for the default) hasn't silently regressed out of the prompt.
        with tempfile.TemporaryDirectory() as workdir:
            system_prompt, _, _, _ = build_synth_agent(workdir)
        self.assertIn('list_platform_libraries("sky130hd")', system_prompt)
        self.assertIn("actual resolved default file names", system_prompt)

    def test_system_prompt_requires_report_before_next_step_question(self):
        # Regression guard for a real observed bug: a synthesis run's response
        # was ONLY "Would you like to proceed with LEF mapping?" -- the model
        # skipped the mandatory report (cell count, area, path) entirely and
        # sent just the next-step question. Guards that the explicit
        # ordering/no-skipping instruction hasn't regressed out of the prompt.
        with tempfile.TemporaryDirectory() as workdir:
            system_prompt, _, _, _ = build_synth_agent(workdir)
        self.assertIn("never send the second part (the question) without the first", system_prompt)
        part1_idx = system_prompt.index("PART 1")
        part2_idx = system_prompt.index("PART 2")
        self.assertLess(part1_idx, part2_idx)

if __name__ == "__main__":
    unittest.main()
