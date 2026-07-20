from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional


class RunLogger:
    def __init__(self, run_root: Path, run_id: str, stage_name: str, stage_id: Optional[str] = None):
        self.run_root = run_root
        self.run_id = run_id
        self.stage_name = stage_name
        self.stage_id = stage_id or stage_name
        self.log_path = run_root / "logs" / f"{stage_name}.jsonl"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)

    def log(self, message: str, level: str = "info", extra: Optional[Dict[str, Any]] = None) -> None:
        event: Dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            "run_id": self.run_id,
            "stage_name": self.stage_name,
            "stage_id": self.stage_id,
            "level": level,
            "message": message,
        }
        if extra is not None:
            event["extra"] = extra

        with self.log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, sort_keys=True))
            handle.write("\n")
