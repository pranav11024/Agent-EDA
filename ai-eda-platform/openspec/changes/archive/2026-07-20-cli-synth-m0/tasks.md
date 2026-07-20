# cli-synth-m0

Scope:

- backend/cli.py: add a new `synth` subcommand for deterministic synthesis of a RTL file.
  - `python -m backend.cli synth <rtl_file> --top <module>`
  - loads `backend/config/platform.yaml`
  - creates a run using the manifest layer
  - writes the gate-level netlist artifact under the configured `runs_dir`
  - prints stage results and a manifest summary

- backend/tools/abc_adapter.py: add a thin ABC tool adapter registered under the `abc` stage.
  - uses the same `ToolRunner` contract
  - converts a netlist from the Yosys stage into a second stage artifact

- backend/tests/fixtures/sample_rtl/counter.v: add a minimal RTL fixture for CLI validation.

Acceptance criteria:

- CLI runs without any AI/agent layer.
- `synth` calls the Yosys adapter then the ABC adapter.
- `runs/<run_id>/<stage>/...` layout is used and recorded.
- manifest JSON is produced for the run.
- structured per-stage JSONL logs are emitted.
- CLI output contains stage results and manifest summary.
