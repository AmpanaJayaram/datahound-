"""The agents. Each has one job; the orchestrator wires them together from YAML."""

from ..core import Agent
from .analysis import EnforcementLinker, ReliefModel, SpikeDetector
from .collectors import (
    CFPBComplaintsCollector,
    EnforcementCrawler,
    EnforcementDetail,
    EnforcementScout,
)
from .reporting import Critic, Reporter
from .validator import Validator

REGISTRY: dict[str, type[Agent]] = {
    cls.name: cls
    for cls in (
        CFPBComplaintsCollector,
        EnforcementCrawler,
        Validator,
        EnforcementScout,
        EnforcementDetail,
        SpikeDetector,
        ReliefModel,
        EnforcementLinker,
        Reporter,
        Critic,
    )
}

__all__ = ["REGISTRY"]
