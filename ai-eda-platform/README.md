# AI-EDA Orchestration Platform

This repository is the orchestration layer only. It does not build or vendor the EDA
toolchain itself. Instead, it wraps external dependencies already installed or built on
this machine: Yosys, ABC, OpenROAD, OpenSTA, and KLayout.

The backend is Python + FastAPI. LLM calls are routed through an OpenRouter-backed
provider abstraction. No GUI work starts until Prompt 13.
