from __future__ import annotations

from collections.abc import Callable, Iterator

import pytest

from self_healing_agent.config import Settings
from self_healing_agent.models import RiskLevel
from self_healing_agent.orchestrator import SelfHealingAgent


@pytest.fixture
def make_agent() -> Iterator[Callable[..., SelfHealingAgent]]:
    agents: list[SelfHealingAgent] = []

    def factory(**overrides: object) -> SelfHealingAgent:
        values: dict[str, object] = {
            "database_path": ":memory:",
            "dry_run": True,
            "auto_execute": False,
            "auto_execute_max_risk": RiskLevel.LOW,
            "llm_enabled": False,
        }
        values.update(overrides)
        settings = Settings(_env_file=None, **values)
        agent = SelfHealingAgent(settings)
        agents.append(agent)
        return agent

    yield factory
    for agent in agents:
        agent.close()
