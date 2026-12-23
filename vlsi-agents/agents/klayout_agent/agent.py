import os

from agents.klayout_agent.tools import get_bound_tools, TOOL_SCHEMAS

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SYSTEM_PROMPT_PATH = os.path.join(SCRIPT_DIR, "system_prompt.md")

DESCRIPTION = (
    "Exports a final GDS layout from a routed DEF (openroad_agent's run_routing output) "
    "using KLayout's def2stream.py, then opens it in the KLayout GUI viewer. Use for: "
    "generating a GDS/stream file, tapeout-ready layout export, or viewing a routed design "
    "in KLayout. Requires place-and-route (openroad_agent) to have completed first."
)

DEFAULT_MODEL = "google/gemini-2.5-pro"
MAX_TURNS = 25

def build(workdir: str) -> tuple[str, str, dict[str, callable], list]:
    """
    Construct the (system_prompt, model, tools, tool_schemas) needed for an
    AgentSession running the KLayout GDS-export agent, scoped to the given
    workdir. Mirrors agents/synth_agent/agent.py's shape.
    """
    if not os.path.exists(SYSTEM_PROMPT_PATH):
        raise FileNotFoundError(f"system_prompt.md not found at {SYSTEM_PROMPT_PATH}")

    with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
        system_prompt = f.read()

    tools = get_bound_tools(workdir, agent_dir=SCRIPT_DIR)
    model = os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)

    return system_prompt, model, tools, TOOL_SCHEMAS
