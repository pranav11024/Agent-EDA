from __future__ import annotations

import argparse
import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import yaml

from backend.state.manifest import RunManifest, run_root_path
from backend.tools.abc_adapter import ABCAdapter
from backend.tools.yosys_adapter import YosysAdapter
from backend.tools.base import ToolResult


def load_platform_config(config_path: Path) -> Dict[str, Any]:
    with config_path.open("r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def compute_sha256(file_path: Path) -> str:
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8192), b""):
            digest.update(chunk)
    return digest.hexdigest()


def format_result(result: ToolResult) -> str:
    return (
        f"exit_code={result.exit_code} stdout={result.stdout.strip()[:200]!r} "
        f"stderr={result.stderr.strip()[:200]!r}"
    )


def synth_command(args: argparse.Namespace) -> int:
    project_root = Path(__file__).resolve().parent
    config_path = project_root / "config" / "platform.yaml"
    config = load_platform_config(config_path)

    rtl_path = Path(args.rtl_file).resolve()
    if not rtl_path.exists():
        print(f"ERROR: RTL file not found: {rtl_path}")
        return 1

    runs_dir = Path(config.get("runs_dir", "runs"))
    if not runs_dir.is_absolute():
        runs_dir = project_root / runs_dir
    runs_dir.mkdir(parents=True, exist_ok=True)

    run_id = datetime.now(timezone.utc).strftime("run-%Y%m%dT%H%M%SZ")
    rtl_hash = compute_sha256(rtl_path)

    yosys_path = config["tools"]["yosys"]
    abc_path = config["tools"]["abc"]
    run_params = {"top": args.top if args.top else ""}
    tool_versions = {
        "yosys": Path(yosys_path).name,
        "abc": Path(abc_path).name,
    }

    y_adapter = YosysAdapter(yosys_path, runs_dir)
    y_result, y_manifest = y_adapter.run_synthesis_stage(
        run_id=run_id,
        rtl_file=rtl_path,
        top_module=args.top,
        parameters=run_params,
        tool_version=tool_versions["yosys"],
        timeout=args.timeout,
    )

    stages = [y_manifest]
    if y_result.exit_code != 0:
        manifest = RunManifest(
            run_id=run_id,
            rtl_hash=rtl_hash,
            stages=stages,
            tool_versions=tool_versions,
            parameters=run_params,
            started_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            completed_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
            metrics={},
        )
        manifest.save(run_root_path(runs_dir, run_id))
        print(f"Yosys synthesis failed: {format_result(y_result)}")
        print(f"Manifest written to {runs_dir / run_id / 'manifest.json'}")
        return 2

    abc_adapter = ABCAdapter(abc_path, runs_dir)
    synthesis_netlist = run_root_path(runs_dir, run_id) / "synthesis" / "synthesis_netlist.v"
    abc_netlist = run_root_path(runs_dir, run_id) / "abc" / "abc_netlist.v"

    abc_result, abc_manifest = abc_adapter.run_abc_stage(
        run_id=run_id,
        input_netlist=synthesis_netlist,
        output_netlist=abc_netlist,
        parameters=run_params,
        tool_version=tool_versions["abc"],
        timeout=args.timeout,
    )
    stages.append(abc_manifest)

    manifest = RunManifest(
        run_id=run_id,
        rtl_hash=rtl_hash,
        stages=stages,
        tool_versions=tool_versions,
        parameters=run_params,
        started_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        completed_at=datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        metrics={},
    )
    manifest.save(run_root_path(runs_dir, run_id))

    print(f"Run ID: {run_id}")
    print(f"RTL hash: {rtl_hash}")
    print(f"Runs directory: {runs_dir / run_id}")
    print(f"Stage 1: synthesis -> {format_result(y_result)}")
    print(f"Stage 2: abc -> {format_result(abc_result)}")
    print(f"Manifest saved to {runs_dir / run_id / 'manifest.json'}")
    print(f"Gate-level netlist: {abc_netlist}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AI-EDA orchestration CLI")
    subparsers = parser.add_subparsers(dest="command")

    synth_parser = subparsers.add_parser("synth", help="Run synthesis on an RTL file")
    synth_parser.add_argument("rtl_file", help="Path to the RTL source file")
    synth_parser.add_argument("--top", required=True, help="Top-level module name")
    synth_parser.add_argument("--timeout", type=float, default=120.0, help="Timeout in seconds for each stage")

    args = parser.parse_args()
    if args.command == "synth":
        return synth_command(args)

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
