from __future__ import annotations

import subprocess
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Sequence, Union


@dataclass(frozen=True)
class ToolResult:
    stdout: str
    stderr: str
    exit_code: int
    artifacts: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Success(ToolResult):
    pass


@dataclass(frozen=True)
class ToolFailure(ToolResult):
    pass


@dataclass(frozen=True)
class ConfigError(ToolResult):
    pass


@dataclass(frozen=True)
class Timeout(ToolResult):
    pass


class ToolRunner(ABC):
    @abstractmethod
    def run(
        self,
        command: Union[str, Sequence[str]],
        workdir: Union[str, Path],
        timeout: float,
    ) -> ToolResult:
        """Run a tool command inside a working directory and return a typed result."""
        raise NotImplementedError

    def _execute_command(
        self,
        command: Union[str, Sequence[str]],
        workdir: Union[str, Path],
        timeout: float,
    ) -> ToolResult:
        workdir_path = Path(workdir)
        shell_mode = isinstance(command, str)
        try:
            completed = subprocess.run(
                command,
                cwd=workdir_path,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=shell_mode,
                check=False,
            )
            stdout = completed.stdout or ""
            stderr = completed.stderr or ""
            artifacts: List[str] = []
            if completed.returncode == 0:
                return Success(stdout=stdout, stderr=stderr, exit_code=0, artifacts=artifacts)
            return ToolFailure(
                stdout=stdout,
                stderr=stderr,
                exit_code=completed.returncode,
                artifacts=artifacts,
            )
        except subprocess.TimeoutExpired as exc:
            return Timeout(
                stdout=getattr(exc, "output", "") or "",
                stderr=(getattr(exc, "stderr", "") or "") + f"[timeout expired after {timeout}s]",
                exit_code=-1,
                artifacts=[],
            )
        except FileNotFoundError as exc:
            return ConfigError(
                stdout="",
                stderr=str(exc),
                exit_code=-1,
                artifacts=[],
            )
        except Exception as exc:
            return ToolFailure(
                stdout="",
                stderr=str(exc),
                exit_code=-1,
                artifacts=[],
            )
