from __future__ import annotations

import subprocess
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Sequence

from backend.state.logging import RunLogger
from backend.state.manifest import RunManifest, StageManifest, run_root_path
from backend.tools.base import ToolFailure, ToolRunner, ToolResult, Success, Timeout, ConfigError
from backend.tools.registry import register_tool_adapter_for


def _now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


@register_tool_adapter_for("synthesis")
class YosysAdapter(ToolRunner):
    def __init__(self, yosys_path: str, runs_dir: Path):
        self.yosys_path = Path(yosys_path)
        self.runs_dir = runs_dir

    def run(self, command: Sequence[str] | str, workdir: Path | str, timeout: float) -> ToolResult:
        return self._execute_command(command, workdir, timeout)

    def run_synthesis_stage(
        self,
        run_id: str,
        rtl_hash: str,
        script_contents: str,
        parameters: Dict[str, Any],
        tool_version: str,
        timeout: float,
    ) -> ToolResult:
        run_root = run_root_path(self.runs_dir, run_id)
        stage_name = "synthesis"
        stage_dir = run_root / stage_name
        stage_dir.mkdir(parents=True, exist_ok=True)

        script_path = stage_dir / "synthesis.ys"
        script_path.write_text(script_contents, encoding="utf-8")

        command = [str(self.yosys_path), "-q", "-f", "ys", str(script_path)]
        logger = RunLogger(run_root, run_id, stage_name)
        logger.log("Starting Yosys synthesis stage", extra={"command": command, "parameters": parameters})

        started_at = _now_iso()
        result = self._execute_command(command, stage_dir, timeout)
        completed_at = _now_iso()
        logger.log(
            "Yosys synthesis completed",
            level="info" if result.exit_code == 0 else "error",
            extra={"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr},
        )

        stage_manifest = StageManifest(
            stage_name=stage_name,
            tool_version=tool_version,
            parameters=parameters,
            artifact_paths={
                "script": str(script_path.relative_to(run_root)),
            },
            started_at=started_at,
            completed_at=completed_at,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            metrics={},
        )

        manifest = RunManifest(
            run_id=run_id,
            rtl_hash=rtl_hash,
            stages=[stage_manifest],
            tool_versions={stage_name: tool_version},
            parameters=parameters,
            started_at=None,
            completed_at=None,
            metrics={},
        )
        manifest.save(run_root)
        return result
