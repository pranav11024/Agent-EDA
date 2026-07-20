import tempfile
import unittest
from pathlib import Path

from backend.tools.base import ConfigError, Success, Timeout, ToolFailure, ToolRunner
from backend.tools.registry import get_tool_adapter, register_tool_adapter, registered_tool_stages


class DummyToolRunner(ToolRunner):
    def run(self, command, workdir, timeout):
        return self._execute_command(command, workdir, timeout)


class ToolRunnerBaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = DummyToolRunner()
        self.working_dir = Path(tempfile.mkdtemp())

    def test_success_result(self):
        result = self.runner.run(["python3", "-c", "print(\"ok\")"], self.working_dir, timeout=5)
        self.assertIsInstance(result, Success)
        self.assertEqual(result.exit_code, 0)
        self.assertIn("ok", result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(result.artifacts, [])

    def test_tool_failure_result(self):
        result = self.runner.run(
            ["python3", "-c", "import sys; sys.stderr.write('broken\\n'); sys.exit(2)"],
            self.working_dir,
            timeout=5,
        )
        self.assertIsInstance(result, ToolFailure)
        self.assertEqual(result.exit_code, 2)
        self.assertIn("broken", result.stderr)
        self.assertEqual(result.artifacts, [])

    def test_config_error_result(self):
        result = self.runner.run(["nonexistent-binary-should-not-exist"], self.working_dir, timeout=5)
        self.assertIsInstance(result, ConfigError)
        self.assertEqual(result.exit_code, -1)
        self.assertTrue(result.stderr)
        self.assertEqual(result.artifacts, [])

    def test_timeout_result(self):
        result = self.runner.run(
            ["python3", "-c", "import time; time.sleep(1)"],
            self.working_dir,
            timeout=0.1,
        )
        self.assertIsInstance(result, Timeout)
        self.assertEqual(result.exit_code, -1)
        self.assertIn("timeout expired", result.stderr)
        self.assertEqual(result.artifacts, [])

    def test_registry_registration_and_retrieval(self):
        stage_name = "synthesis-test"

        class RegistryRunner(ToolRunner):
            def run(self, command, workdir, timeout):
                return self._execute_command(command, workdir, timeout)

        register_tool_adapter(stage_name, RegistryRunner)
        adapter_cls = get_tool_adapter(stage_name)
        self.assertIs(adapter_cls, RegistryRunner)
        self.assertIn(stage_name, registered_tool_stages())


if __name__ == "__main__":
    unittest.main()
