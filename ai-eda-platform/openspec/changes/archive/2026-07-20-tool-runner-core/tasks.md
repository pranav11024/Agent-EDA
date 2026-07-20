# tool-runner-core

Scope:

- backend/tools/base.py: define an abstract `ToolRunner` interface with a single `run(command, workdir, timeout) -> ToolResult` method.
- backend/tools/base.py: define a typed `ToolResult` contract with four result variants:
  - `Success`
  - `ToolFailure`
  - `ConfigError`
  - `Timeout`

Each variant must carry:
- `stdout`
- `stderr`
- `exit_code`
- `artifacts: list[str]`

Callers must never see a raw exception cross an agent boundary; adapter implementations should catch exceptions and convert them into one of the typed result variants.

- backend/tools/registry.py: provide a registration seam so tool adapters can register themselves under a stage name string such as `synthesis`, `physical`, `sta`, `gds`.
- backend/tests/test_tool_runner_base.py: exercise all four result types against a trivial shell command or failure mode.

Acceptance criteria:

- `ToolRunner` is abstract and reusable by EDA tool adapters.
- `ToolResult` variants are strongly typed and explicit.
- `registry.py` supports registering and retrieving adapters by stage name.
- tests cover `Success`, `ToolFailure`, `ConfigError`, and `Timeout` without leaking raw exceptions.
