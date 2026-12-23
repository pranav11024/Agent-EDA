from dataclasses import dataclass
from typing import Callable, Literal, Optional

from agents.synth_agent import agent as synth_agent
from agents.openroad_agent import agent as openroad_agent
from agents.klayout_agent import agent as klayout_agent

@dataclass(frozen=True)
class AgentSpec:
    """
    A registered sub-agent the master agent can delegate to.

    name: unique identifier, also the value passed as delegate_to_agent's agent_name.
    description: shown to the master LLM so it can decide when to route to this agent.
    status: "implemented" agents are actually delegated to; "placeholder" agents are
        short-circuited by the master with a canned "not yet implemented" message,
        so their build is never called.
    build: (workdir) -> (system_prompt, model, tools, tool_schemas) for constructing
        this agent's AgentSession. None for placeholders.
    max_turns: preferred max_turns for this agent's AgentSession when delegated to
        (mirrors what its own standalone CLI uses, e.g. synth_agent's 40). Unused
        for placeholders.
    """
    name: str
    description: str
    status: Literal["implemented", "placeholder"]
    build: Optional[Callable[[str], tuple]]
    max_turns: int = 25

REGISTRY: list[AgentSpec] = [
    AgentSpec(
        name="synth_agent",
        description=synth_agent.DESCRIPTION,
        status="implemented",
        build=synth_agent.build,
        max_turns=synth_agent.MAX_TURNS,
    ),
    AgentSpec(
        name="openroad_agent",
        description=openroad_agent.DESCRIPTION,
        status="implemented",
        build=openroad_agent.build,
        max_turns=openroad_agent.MAX_TURNS,
    ),
    AgentSpec(
        name="klayout_agent",
        description=klayout_agent.DESCRIPTION,
        status="implemented",
        build=klayout_agent.build,
        max_turns=klayout_agent.MAX_TURNS,
    ),
]

def get_agent_spec(name: str) -> Optional[AgentSpec]:
    for spec in REGISTRY:
        if spec.name == name:
            return spec
    return None
