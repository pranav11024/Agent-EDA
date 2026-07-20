from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional


JsonDict = Dict[str, Any]


def _now_iso() -> str:
    return datetime.utcnow().replace(microsecond=0).isoformat() + "Z"


def run_root_path(runs_dir: Path, run_id: str) -> Path:
    return runs_dir / run_id


def stage_path(runs_dir: Path, run_id: str, stage_name: str) -> Path:
    return run_root_path(runs_dir, run_id) / stage_name


@dataclass
class StageManifest:
    stage_name: str
    tool_version: str
    parameters: JsonDict = field(default_factory=dict)
    artifact_paths: JsonDict = field(default_factory=dict)
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    stdout: str = ""
    stderr: str = ""
    exit_code: int = 0
    metrics: JsonDict = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return asdict(self)

    @classmethod
    def from_dict(cls, source: JsonDict) -> "StageManifest":
        return cls(
            stage_name=source.get("stage_name", ""),
            tool_version=source.get("tool_version", ""),
            parameters=source.get("parameters", {}),
            artifact_paths=source.get("artifact_paths", {}),
            started_at=source.get("started_at"),
            completed_at=source.get("completed_at"),
            stdout=source.get("stdout", ""),
            stderr=source.get("stderr", ""),
            exit_code=source.get("exit_code", 0),
            metrics=source.get("metrics", {}),
        )


@dataclass
class RunManifest:
    run_id: str
    rtl_hash: str
    stages: List[StageManifest] = field(default_factory=list)
    tool_versions: JsonDict = field(default_factory=dict)
    parameters: JsonDict = field(default_factory=dict)
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    metrics: JsonDict = field(default_factory=dict)

    def to_dict(self) -> JsonDict:
        return {
            "run_id": self.run_id,
            "rtl_hash": self.rtl_hash,
            "stages": [stage.to_dict() for stage in self.stages],
            "tool_versions": self.tool_versions,
            "parameters": self.parameters,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "metrics": self.metrics,
        }

    @classmethod
    def from_dict(cls, source: JsonDict) -> "RunManifest":
        return cls(
            run_id=source.get("run_id", ""),
            rtl_hash=source.get("rtl_hash", ""),
            stages=[StageManifest.from_dict(stage) for stage in source.get("stages", [])],
            tool_versions=source.get("tool_versions", {}),
            parameters=source.get("parameters", {}),
            started_at=source.get("started_at"),
            completed_at=source.get("completed_at"),
            metrics=source.get("metrics", {}),
        )

    def save(self, run_root: Path) -> None:
        run_root.mkdir(parents=True, exist_ok=True)
        self.started_at = self.started_at or _now_iso()
        manifest_path = run_root / "manifest.json"
        with manifest_path.open("w", encoding="utf-8") as handle:
            json.dump(self.to_dict(), handle, indent=2)

    @classmethod
    def load(cls, run_root: Path) -> "RunManifest":
        manifest_path = run_root / "manifest.json"
        with manifest_path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        return cls.from_dict(payload)


def describe_run_tree(runs_dir: Path, run_id: str) -> Path:
    return run_root_path(runs_dir, run_id)
