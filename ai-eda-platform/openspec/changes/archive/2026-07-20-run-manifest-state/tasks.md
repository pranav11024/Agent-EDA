# run-manifest-state

Scope:

- backend/state/manifest.py: define the run manifest data model for a directory tree plus structured manifest record.
  - record input RTL hash
  - stage-by-stage artifact paths (netlist, DEF, SPEF, GDS)
  - tool versions
  - parameters
  - timestamps
  - derived metrics (area, WNS/TNS, congestion score, power estimate)
  - stage results and metadata are stored as structured data and never re-parsed from logs.

- backend/state/db.py: implement a file-based SQLite schema with `runs` and `stages` tables.
  - store run metadata and stage records as JSON where appropriate
  - read/write access patterns are zero-op and file-based

- backend/state/logging.py: implement structured JSONL logging per run and per stage.
  - logs are separate from human-readable console streams
  - each event is tagged with `run_id` and `stage_name` for traceability

- backend/config/platform.yaml: configure the base path for run storage using a `runs_dir` setting.
- backend/tools/yosys_adapter.py: wire the Yosys stage adapter to write artifacts and stage result through the manifest and logger.
- backend/tests/test_manifest_state.py: cover manifest save/load round-trips and JSONL log tagging.

Acceptance criteria:

- `RunManifest` and `StageManifest` model run state as structured data.
- SQLite schema supports run and stage records.
- JSONL logging records per-run and per-stage events with traceable tags.
- Yosys adapter writes a manifest file and stage log entries during a run.
- Tests verify manifest round-trips and JSONL log tagging.
