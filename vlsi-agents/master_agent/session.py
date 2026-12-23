import os
import shutil
import uuid

from shared.agent_loop import AgentSession
from agents.registry import REGISTRY, get_agent_spec

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
SYSTEM_PROMPT_PATH = os.path.join(SCRIPT_DIR, "system_prompt.md")

DEFAULT_MODEL = "google/gemini-2.5-pro"
MAX_TURNS = 25

def _build_agent_list_text() -> str:
    return "\n".join(f"- {spec.name} (status: {spec.status}): {spec.description}" for spec in REGISTRY)

def _build_delegate_tool_schema() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "delegate_to_agent",
            "description": "Hand off a task to a registered specialist agent and return its response.",
            "parameters": {
                "type": "object",
                "properties": {
                    "agent_name": {
                        "type": "string",
                        "enum": [spec.name for spec in REGISTRY],
                        "description": "Which registered agent should handle this task."
                    },
                    "task": {
                        "type": "string",
                        "description": (
                            "The task/request to hand to that agent, including all relevant "
                            "details (module names, specific instructions). If this is a "
                            "reply to a question the agent asked, pass the user's reply "
                            "through essentially unedited. Do not rely on file paths "
                            "mentioned in this text alone -- also list them in file_paths."
                        )
                    },
                    "file_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": (
                            "Absolute or repo-relative paths to any local files (e.g. a "
                            "Verilog source file) the user referenced that the delegated "
                            "agent will need. These are copied into that agent's own "
                            "sandboxed working directory before its task begins -- the "
                            "agent cannot read files from outside its workdir on its own, "
                            "so any file the user mentions MUST be listed here or the "
                            "agent will not be able to find it. Omit only if the task "
                            "genuinely involves no local file."
                        )
                    }
                },
                "required": ["agent_name", "task"]
            }
        }
    }

class MasterSession:
    """
    Chat session for the master agent. Owns its own AgentSession (its reasoning
    loop) plus a delegate_to_agent tool that lazily creates and reuses one
    AgentSession per delegated agent_name, so a sub-agent's own follow-up
    question can be resumed correctly on a later delegation call rather than
    restarting that agent's conversation from scratch.

    All agents delegated to within one MasterSession share a single on-disk
    workdir, keyed only by conversation_id (agents/work/sessions/<id>/, not a
    separate agents/<agent_name>/work/sessions/<id>/ per agent) -- e.g. a
    netlist synth_agent writes to out/foo_mapped.v is then directly visible to
    openroad_agent's load_design in the SAME directory, with no copy step
    needed between them. Each agent still gets its own tool/system-prompt
    binding (via spec.build(workdir)) and its own AgentSession, only the
    physical directory is shared.
    """

    def __init__(self, conversation_id: str = None, model: str = None, max_turns: int = MAX_TURNS):
        self.conversation_id = conversation_id or str(uuid.uuid4())
        self.model = model or os.getenv("OPENROUTER_MODEL", DEFAULT_MODEL)
        self._sub_sessions: dict[str, AgentSession] = {}

        with open(SYSTEM_PROMPT_PATH, "r", encoding="utf-8") as f:
            template = f.read()
        system_prompt = template.format(agent_list=_build_agent_list_text())

        tools = {"delegate_to_agent": self._delegate_to_agent}
        tool_schemas = [_build_delegate_tool_schema()]

        self._session = AgentSession(system_prompt, self.model, tools, tool_schemas, max_turns=max_turns)

    def send(self, user_text: str) -> dict:
        return self._session.send(user_text)

    def _delegate_to_agent(self, agent_name: str, task: str, file_paths: list[str] = None) -> str:
        spec = get_agent_spec(agent_name)
        if spec is None:
            return f"Error: '{agent_name}' is not a registered agent."

        if spec.status == "placeholder":
            return (
                f"{agent_name} is not yet implemented. Do not attempt to delegate "
                f"further for this request; tell the user directly."
            )

        workdir = os.path.join(PROJECT_ROOT, "sessions", self.conversation_id)

        if agent_name not in self._sub_sessions:
            os.makedirs(workdir, exist_ok=True)
            system_prompt, model, tools, tool_schemas = spec.build(workdir)
            self._sub_sessions[agent_name] = AgentSession(
                system_prompt, model, tools, tool_schemas, max_turns=spec.max_turns
            )

        task = self._augment_task_with_files(task, workdir, file_paths)

        sub_session = self._sub_sessions[agent_name]
        result = sub_session.send(task)
        return result["final_text"]

    @staticmethod
    def _augment_task_with_files(task: str, workdir: str, file_paths: list[str] = None) -> str:
        """
        Copy any referenced local files into the sub-agent's sandboxed workdir
        (it cannot read from outside its own workdir), and append a note telling
        it what's now available under which filename -- mirroring the
        copy-before-invoke step the standalone CLI (run.py) does automatically.
        """
        if not file_paths:
            return task

        copied, missing = [], []
        for path in file_paths:
            abs_path = os.path.expanduser(path)
            if not os.path.isabs(abs_path):
                abs_path = os.path.join(PROJECT_ROOT, abs_path)
            abs_path = os.path.abspath(abs_path)

            if os.path.isfile(abs_path):
                basename = os.path.basename(abs_path)
                shutil.copy2(abs_path, os.path.join(workdir, basename))
                copied.append(basename)
            else:
                missing.append(path)

        note_lines = []
        if copied:
            note_lines.append(
                "Files copied into your working directory, available under these "
                "filenames (use these exact relative filenames, not the original "
                "paths below): " + ", ".join(copied)
            )
        if missing:
            note_lines.append("These referenced paths could not be found: " + ", ".join(missing))

        if not note_lines:
            return task
        return task + "\n\n" + "\n".join(note_lines)
