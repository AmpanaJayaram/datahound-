"""Agent contract.

An agent is a unit of work with one job, typed parameters and named outputs. Agents
never call each other directly: they read upstream artifacts, write their own, and may
ask the orchestrator to schedule follow-up tasks (``AgentOutput.spawn``). That keeps
every hand-off on disk, hashed and replayable.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar

from .artifacts import Artifact, ArtifactStore


class QualityGateError(RuntimeError):
    """Raised when data fails a contract. The orchestrator does not retry these."""


@dataclass
class TaskSpec:
    id: str
    agent: str
    params: dict[str, Any] = field(default_factory=dict)
    needs: list[str] = field(default_factory=list)
    retries: int = 1
    timeout: float | None = None
    cache: bool = True


@dataclass
class AgentOutput:
    artifacts: dict[str, Any] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)
    spawn: list[TaskSpec] = field(default_factory=list)


class Inputs:
    """Read-only view of the artifacts produced by a task's upstream tasks."""

    def __init__(self, artifacts: dict[str, list[Artifact]]) -> None:
        self._by_name = artifacts

    def names(self) -> list[str]:
        return sorted(self._by_name)

    def has(self, name: str) -> bool:
        return name in self._by_name

    def get(self, name: str) -> Any:
        """Load one artifact. Tables produced by several tasks are concatenated."""
        found = self._by_name.get(name)
        if not found:
            raise KeyError(f"no upstream artifact named {name!r}; have {self.names()}")
        if len(found) == 1:
            return ArtifactStore.load(found[0])
        merged: list[Any] = []
        for art in found:
            data = ArtifactStore.load(art)
            if not isinstance(data, list):
                raise TypeError(f"{name!r} is produced by several tasks but is not a table")
            merged.extend(data)
        return merged


@dataclass
class AgentContext:
    run_id: str
    task_id: str
    settings: dict[str, Any]
    llm: Any  # datahound.llm.LLM
    log: logging.Logger


class Agent(ABC):
    name: ClassVar[str]
    version: ClassVar[str] = "1"
    description: ClassVar[str] = ""

    def __init__(self, **params: Any) -> None:
        self.params = params

    @abstractmethod
    async def run(self, ctx: AgentContext, inputs: Inputs) -> AgentOutput: ...
