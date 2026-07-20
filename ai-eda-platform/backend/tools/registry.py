from __future__ import annotations

from typing import Dict, Iterable, Type

from .base import ToolRunner


_tool_adapter_registry: Dict[str, Type[ToolRunner]] = {}


def register_tool_adapter(stage: str, adapter_cls: Type[ToolRunner]) -> None:
    normalized_stage = stage.strip().lower()
    if not normalized_stage:
        raise ValueError("Stage name must be a non-empty string")
    if normalized_stage in _tool_adapter_registry:
        raise ValueError(f"An adapter is already registered for stage '{stage}'")
    _tool_adapter_registry[normalized_stage] = adapter_cls


def get_tool_adapter(stage: str) -> Type[ToolRunner]:
    normalized_stage = stage.strip().lower()
    if normalized_stage not in _tool_adapter_registry:
        raise KeyError(f"No adapter registered for stage '{stage}'")
    return _tool_adapter_registry[normalized_stage]


def registered_tool_stages() -> Iterable[str]:
    return tuple(_tool_adapter_registry.keys())


def register_tool_adapter_for(stage: str):
    def decorator(adapter_cls: Type[ToolRunner]) -> Type[ToolRunner]:
        register_tool_adapter(stage, adapter_cls)
        return adapter_cls

    return decorator
