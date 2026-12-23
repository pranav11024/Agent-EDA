import os

from shared.tools import get_bound_tools, TOOL_SCHEMAS

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYSTEM_PROMPT_PATH = os.path.join(SCRIPT_DIR, "system_prompt.md")

DESCRIPTION = (
    "Runs Yosys synthesis, tech-mapping, and reports cell/DFF/latch/area "
    "statistics from Verilog RTL. Use for: synthesizing a design, checking "
    "cell/DFF/flip-flop/latch counts, checking whether a design is "
    "combinational/sequential, mapping a design to a standard-cell library "
    "(e.g. sky130) or running LEF/liberty tech-mapping."
)

DEFAULT_MODEL = "google/gemini-2.5-pro"
MAX_TURNS = 40

def build(workdir: str) -> tuple[str, str, dict[str, callable], list]:
    """
    Construct the (system_prompt, model, tools, tool_schemas) needed for an
    AgentSession running the synthesis agent, scoped to the given workdir.
    Shared by the standalone CLI (run.py) and the agent registry, so both
    build the agent identically from one source of truth.
    """
    if not os.path.exists(SYSTEM_PROMPT_PATH):
        raise FileNotFoundError(f"system_prompt.md not found at {SYSTEM_PROMPT_PATH}")

    with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
        system_prompt = f.read()

    tools = get_bound_tools(workdir, agent_dir=SCRIPT_DIR)
    model = os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)

    return system_prompt, model, tools, TOOL_SCHEMAS
