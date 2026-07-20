from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Sequence, Tuple

from backend.state.logging import RunLogger
from backend.state.manifest import StageManifest, run_root_path
from backend.tools.base import ToolRunner, ToolResult
from backend.tools.registry import register_tool_adapter_for


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


@register_tool_adapter_for("abc")
class ABCAdapter(ToolRunner):
    def __init__(self, abc_path: str, runs_dir: Path):
        self.abc_path = Path(abc_path)
        self.runs_dir = runs_dir

    def run(self, command: Sequence[str] | str, workdir: Path | str, timeout: float) -> ToolResult:
        return self._execute_command(command, workdir, timeout)

    def run_abc_stage(
        self,
        run_id: str,
        input_netlist: Path,
        output_netlist: Path,
        parameters: Dict[str, Any],
        tool_version: str,
        timeout: float,
    ) -> Tuple[ToolResult, StageManifest]:
        run_root = run_root_path(self.runs_dir, run_id)
        stage_name = "abc"
        stage_dir = run_root / stage_name
        stage_dir.mkdir(parents=True, exist_ok=True)

        output_netlist.parent.mkdir(parents=True, exist_ok=True)

        command = [
            str(self.abc_path),
            "-c",
            f"read_verilog {input_netlist}; write_verilog {output_netlist}; quit",
        ]
        logger = RunLogger(run_root, run_id, stage_name)
        logger.log("Starting ABC stage", extra={"command": command, "parameters": parameters})

        started_at = _now_iso()
        result = self._execute_command(command, stage_dir, timeout)
        completed_at = _now_iso()
        logger.log(
            "ABC stage completed",
            level="info" if result.exit_code == 0 else "error",
            extra={"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr},
        )

        stage_manifest = StageManifest(
            stage_name=stage_name,
            tool_version=tool_version,
            parameters=parameters,
            artifact_paths={
                "input_netlist": str(input_netlist.relative_to(run_root)),
                "output_netlist": str(output_netlist.relative_to(run_root)),
            },
            started_at=started_at,
            completed_at=completed_at,
            stdout=result.stdout,
            stderr=result.stderr,
            exit_code=result.exit_code,
            metrics={},
        )
        return result, stage_manifest
