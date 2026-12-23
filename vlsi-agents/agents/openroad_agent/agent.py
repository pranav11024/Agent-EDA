import os

from agents.openroad_agent.tools import get_bound_tools, TOOL_SCHEMAS

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYSTEM_PROMPT_PATH = os.path.join(SCRIPT_DIR, "system_prompt.md")

DESCRIPTION = (
    "Runs the OpenROAD place-and-route flow on an already synthesized/tech-mapped "
    "gate-level netlist: floorplanning, power planning (tapcell + PDN), global/"
    "detailed placement, clock tree synthesis, global/detailed routing, parasitics "
    "extraction, and final timing/power/area reporting. Use for: floorplanning a "
    "design, running place-and-route, generating a routed DEF, extracting SPEF "
    "parasitics, or reporting WNS/TNS/power/design area after P&R."
)

DEFAULT_MODEL = "google/gemini-2.5-pro"
# Every pipeline stage tool now returns a job_id immediately (see tools.py's
# check_stage_job) instead of blocking for the real openroad run, which can
# take well over an hour (routing/placement especially). That means the
# agent spends extra turns re-polling check_stage_job (each poll only long-
# waits up to 5 minutes server-side) rather than one turn blocking for the
# whole stage -- 40 was tuned for the old synchronous-per-stage flow and is
# not enough headroom for a full 8-stage pipeline's worth of polling turns.
MAX_TURNS = 150

def build(workdir: str) -> tuple[str, str, dict[str, callable], list]:
    """
    Construct the (system_prompt, model, tools, tool_schemas) needed for an
    AgentSession running the OpenROAD place-and-route agent, scoped to the
    given workdir. Mirrors agents/synth_agent/agent.py's shape.
    """
    if not os.path.exists(SYSTEM_PROMPT_PATH):
        raise FileNotFoundError(f"system_prompt.md not found at {SYSTEM_PROMPT_PATH}")

    with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
        system_prompt = f.read()

    tools = get_bound_tools(workdir, agent_dir=SCRIPT_DIR)
    model = os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)

    return system_prompt, model, tools, TOOL_SCHEMAS
