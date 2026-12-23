import argparse
import os
import sys
import shutil
from dotenv import load_dotenv

# Add project root (two levels up from agents/openroad_agent/run.py) to sys.path
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.abspath(os.path.join(SCRIPT_DIR, "../.."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

# Load environment variables
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from shared.agent_loop import run_agent
from shared.llm_client import RateLimitError, LLMTimeoutError
from agents.openroad_agent.agent import build as build_openroad_agent, MAX_TURNS

def parse_args():
    parser = argparse.ArgumentParser(
        description="Run the OpenROAD place-and-route agent on a gate-level netlist."
    )
    parser.add_argument("design_name", help="Name for this design/run (used for the workdir).")
    parser.add_argument("verilog_path", help="Path to the gate-level (tech-mapped) Verilog netlist.")
    parser.add_argument("top_module", help="Top module name to link.")
    parser.add_argument(
        "--task",
        default=None,
        help="Optional free-text additional instructions for this run (e.g. die/core area). "
             "If omitted, you'll be prompted for one interactively."
    )
    return parser.parse_args()

def main():
    args = parse_args()

    design_name = args.design_name
    path_to_verilog = args.verilog_path
    top_module = args.top_module

    if args.task is not None:
        task_text = args.task.strip()
    else:
        task_text = input("Any specific instructions for this run? (press Enter to skip): ").strip()
    WORKDIR = os.path.join(SCRIPT_DIR, "work", design_name)
    os.makedirs(os.path.join(WORKDIR, "out"), exist_ok=True)

    # Copy netlist file to WORKDIR for self-containment and access safety
    if os.path.exists(path_to_verilog):
        abs_verilog_path = os.path.abspath(path_to_verilog)
        verilog_filename = os.path.basename(abs_verilog_path)
        local_verilog_path = os.path.join(WORKDIR, verilog_filename)
        if abs_verilog_path != os.path.abspath(local_verilog_path):
            shutil.copy2(abs_verilog_path, local_verilog_path)
        input_verilog_to_agent = verilog_filename
    else:
        print(f"Warning: Input Verilog path '{path_to_verilog}' not found locally.")
        input_verilog_to_agent = path_to_verilog

    # 2. Build the agent (system prompt + tools bound to WORKDIR)
    try:
        system_prompt, model, tools, tool_schemas = build_openroad_agent(WORKDIR)
    except FileNotFoundError as e:
        print(f"Error: {e}")
        sys.exit(1)

    # 3. Construct user message
    user_message = f"Design name: {design_name}\n" \
                   f"Gate-level netlist path: {input_verilog_to_agent}\n" \
                   f"Top module name: {top_module}\n"
    if task_text:
        user_message += f"\nAdditional instructions from the user: {task_text}\n"

    # 4. Call run_agent
    print(f"Starting OpenROAD Agent for design '{design_name}' using model '{model}'...")
    print(f"Work directory: {WORKDIR}")
    print("-" * 60)

    try:
        result = run_agent(
            system_prompt=system_prompt,
            model=model,
            tools=tools,
            tool_schemas=tool_schemas,
            user_message=user_message,
            max_turns=MAX_TURNS
        )
    except RateLimitError:
        print("OpenRouter free-tier rate limit hit, try again later.")
        sys.exit(1)
    except LLMTimeoutError as e:
        print(str(e))
        sys.exit(1)
    except Exception as e:
        print(f"OpenROAD agent failed to complete: {e}")
        sys.exit(1)

    # 5. Print final report
    print("\n" + "=" * 60)
    print("FINAL REPORT FROM OPENROAD AGENT")
    print("=" * 60)
    print(result.get("final_text", ""))
    print("=" * 60)

if __name__ == "__main__":
    main()
