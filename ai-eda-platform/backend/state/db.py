from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Optional

from .manifest import RunManifest, StageManifest


class RunDatabase:
    def __init__(self, db_path: Path | str):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(str(self.db_path))
        self.connection.row_factory = sqlite3.Row
        self._ensure_schema()

    def _ensure_schema(self) -> None:
        cursor = self.connection.cursor()
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS runs (
                run_id TEXT PRIMARY KEY,
                rtl_hash TEXT,
                tool_versions TEXT,
                parameters TEXT,
                metrics TEXT,
                started_at TEXT,
                completed_at TEXT,
                manifest_path TEXT
            )
            """
        )
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS stages (
                stage_id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT REFERENCES runs(run_id),
                stage_name TEXT,
                tool_version TEXT,
                parameters TEXT,
                artifact_paths TEXT,
                metrics TEXT,
                started_at TEXT,
                completed_at TEXT,
                stdout TEXT,
                stderr TEXT,
                exit_code INTEGER
            )
            """
        )
        self.connection.commit()

    def insert_run(self, run_manifest: RunManifest, manifest_path: Optional[str] = None) -> None:
        cursor = self.connection.cursor()
        cursor.execute(
            "INSERT OR REPLACE INTO runs (run_id, rtl_hash, tool_versions, parameters, metrics, started_at, completed_at, manifest_path) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_manifest.run_id,
                run_manifest.rtl_hash,
                json.dumps(run_manifest.tool_versions),
                json.dumps(run_manifest.parameters),
                json.dumps(run_manifest.metrics),
                run_manifest.started_at,
                run_manifest.completed_at,
                manifest_path,
            ),
        )
        cursor.execute("DELETE FROM stages WHERE run_id = ?", (run_manifest.run_id,))
        for stage in run_manifest.stages:
            cursor.execute(
                "INSERT INTO stages (run_id, stage_name, tool_version, parameters, artifact_paths, metrics, started_at, completed_at, stdout, stderr, exit_code) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_manifest.run_id,
                    stage.stage_name,
                    stage.tool_version,
                    json.dumps(stage.parameters),
                    json.dumps(stage.artifact_paths),
                    json.dumps(stage.metrics),
                    stage.started_at,
                    stage.completed_at,
                    stage.stdout,
                    stage.stderr,
                    stage.exit_code,
                ),
            )
        self.connection.commit()

    def get_run(self, run_id: str) -> Optional[RunManifest]:
        cursor = self.connection.cursor()
        cursor.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,))
        run_row = cursor.fetchone()
        if run_row is None:
            return None
        cursor.execute("SELECT * FROM stages WHERE run_id = ? ORDER BY stage_id", (run_id,))
        stages = [self._row_to_stage(row) for row in cursor.fetchall()]
        return RunManifest(
            run_id=run_row["run_id"],
            rtl_hash=run_row["rtl_hash"],
            stages=stages,
            tool_versions=json.loads(run_row["tool_versions"] or "{}"),
            parameters=json.loads(run_row["parameters"] or "{}"),
            started_at=run_row["started_at"],
            completed_at=run_row["completed_at"],
            metrics=json.loads(run_row["metrics"] or "{}"),
        )

    def _row_to_stage(self, row: sqlite3.Row) -> StageManifest:
        return StageManifest(
            stage_name=row["stage_name"],
            tool_version=row["tool_version"],
            parameters=json.loads(row["parameters"] or "{}"),
            artifact_paths=json.loads(row["artifact_paths"] or "{}"),
            metrics=json.loads(row["metrics"] or "{}"),
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            stdout=row["stdout"],
            stderr=row["stderr"],
            exit_code=row["exit_code"],
        )

    def close(self) -> None:
        self.connection.close()
