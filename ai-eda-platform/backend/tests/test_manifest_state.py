import json
import tempfile
import unittest
from pathlib import Path

from backend.state.db import RunDatabase
from backend.state.logging import RunLogger
from backend.state.manifest import RunManifest, StageManifest, run_root_path


class ManifestStateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp())
        self.run_id = "run-001"
        self.run_root = run_root_path(self.temp_dir, self.run_id)
        self.run_root.mkdir(parents=True, exist_ok=True)

    def test_manifest_round_trip(self):
        manifest = RunManifest(
            run_id=self.run_id,
            rtl_hash="deadbeef",
            tool_versions={"synthesis": "yosys-1.0"},
            parameters={"opt_level": 2},
            stages=[
                StageManifest(
                    stage_name="synthesis",
                    tool_version="yosys-1.0",
                    parameters={"opt_level": 2},
                    artifact_paths={"netlist": "synthesis/netlist.v"},
                    started_at="2026-07-20T17:00:00Z",
                    completed_at="2026-07-20T17:00:10Z",
                    stdout="ok",
                    stderr="",
                    exit_code=0,
                    metrics={"area": 1000.0},
                )
            ],
            started_at="2026-07-20T17:00:00Z",
            completed_at="2026-07-20T17:00:10Z",
            metrics={"wns": -0.10},
        )
        manifest.save(self.run_root)
        loaded = RunManifest.load(self.run_root)

        self.assertEqual(loaded.run_id, manifest.run_id)
        self.assertEqual(loaded.rtl_hash, manifest.rtl_hash)
        self.assertEqual(loaded.tool_versions, manifest.tool_versions)
        self.assertEqual(loaded.parameters, manifest.parameters)
        self.assertEqual(len(loaded.stages), 1)
        self.assertEqual(loaded.stages[0].stage_name, "synthesis")
        self.assertEqual(loaded.stages[0].artifact_paths["netlist"], "synthesis/netlist.v")
        self.assertEqual(loaded.metrics, manifest.metrics)

    def test_jsonl_logging_tags_run_and_stage(self):
        logger = RunLogger(self.run_root, self.run_id, "synthesis")
        logger.log("Starting", level="info", extra={"phase": "start"})
        logger.log("Done", level="info", extra={"phase": "complete"})

        log_path = self.run_root / "logs" / "synthesis.jsonl"
        self.assertTrue(log_path.exists())

        entries = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(entries), 2)
        expected_phases = {"Starting": "start", "Done": "complete"}
        for entry in entries:
            self.assertEqual(entry["run_id"], self.run_id)
            self.assertEqual(entry["stage_name"], "synthesis")
            self.assertIn("timestamp", entry)
            self.assertIn("message", entry)
            self.assertIn("level", entry)
            self.assertEqual(entry["extra"]["phase"], expected_phases[entry["message"]])

    def test_database_run_persistence(self):
        db_path = self.temp_dir / "run_state.db"
        manifest = RunManifest(
            run_id=self.run_id,
            rtl_hash="faceb00c",
            tool_versions={"synthesis": "yosys-1.0"},
            parameters={"opt_level": 2},
            stages=[
                StageManifest(
                    stage_name="synthesis",
                    tool_version="yosys-1.0",
                    parameters={"opt_level": 2},
                    artifact_paths={"netlist": "synthesis/netlist.v"},
                    started_at="2026-07-20T17:00:00Z",
                    completed_at="2026-07-20T17:00:10Z",
                    stdout="ok",
                    stderr="",
                    exit_code=0,
                    metrics={"area": 1000.0},
                )
            ],
            started_at="2026-07-20T17:00:00Z",
            completed_at="2026-07-20T17:00:10Z",
            metrics={"wns": -0.10},
        )
        db = RunDatabase(db_path)
        db.insert_run(manifest, manifest_path=str(self.run_root / "manifest.json"))
        loaded = db.get_run(self.run_id)
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.run_id, manifest.run_id)
        self.assertEqual(len(loaded.stages), 1)
        self.assertEqual(loaded.stages[0].stage_name, "synthesis")
        db.close()


if __name__ == "__main__":
    unittest.main()
