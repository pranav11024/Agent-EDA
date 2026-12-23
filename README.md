# VLSI EDA Tools and Agents

This repository holds the project files for a VLSI EDA assistant. The open-source EDA
tools (Yosys, ABC, OpenROAD, OpenSTA, KLayout, cudd) are not stored in this repository.
They are expected to be installed separately; see "Getting the tools" below.

A demo of the assistant is available at https://youtu.be/9_WGTtm3gBw.

## Contents

- vlsi-agents: the multi-agent VLSI EDA assistant. It contains a master agent that
  converses with the user and delegates work to specialist agents:
  - synth_agent: runs Yosys synthesis on Verilog designs.
  - openroad_agent: runs the OpenROAD place and route flow on synthesized netlists.
  - klayout_agent: exports a placed and routed design to GDS with KLayout.
- .github: repository prompts and skills.
- Root files: .gitignore and this README.

## Capabilities

- Conversational interface with tool use against an OpenRouter model. The model is
  taken from the OPENROUTER_MODEL environment variable, defaulting to
  google/gemini-2.5-pro.
- Synthesis through Yosys, including netlist generation and statistics.
- Place and route through OpenROAD, in a fixed stage order: load, floorplan, power
  planning, placement, clock tree, routing, parasitics and reports.
- GDS export through KLayout.
- Durable session and job logs for runs.

## Usage

Steps to run the assistant:

1. Install the Python dependencies:
   python3 -m pip install -r vlsi-agents/requirements.txt
2. Set the OpenRouter API key in the environment. The repository does not contain
   any API key:
   export OPENROUTER_API_KEY=<your key>
3. Start the interactive command line interface:
   python3 vlsi-agents/interface/cli.py
4. Alternatively, start the Gradio GUI:
   python3 vlsi-agents/interface/gui.py
5. The agents find the EDA tools through the OPENROAD_BIN, YOSYS_BIN and
   KLAYOUT_BIN environment variables. Without them they fall back to the
   default locations or to the command names on PATH.

## Example

The repository includes a simple_ram example. The Verilog source
vlsi-agents/testcases/simple_ram.v defines a parameterized memory module named
simple_ram, and vlsi-agents/simple_ram_constraints.sdc contains the matching
constraints. A run for this design can be requested by asking the assistant
to synthesize the top module simple_ram.

## Getting the tools

The tool directories are not part of this repository. They can be cloned from
their upstream GitHub repositories:

- Yosys: https://github.com/YosysHQ/yosys
- KLayout: https://github.com/KLayout/KLayout
- OpenROAD: https://github.com/The-OpenROAD-Project/OpenROAD
- OpenROAD flow scripts: https://github.com/The-OpenROAD-Project/OpenROAD-flow-scripts
- OpenSTA: https://github.com/The-OpenROAD-Project/OpenSTA
- ABC: https://github.com/The-OpenROAD-Project/ABC
- Cudd: https://github.com/The-OpenROAD-Project/cudd
