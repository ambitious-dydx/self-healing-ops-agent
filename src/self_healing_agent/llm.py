"""Optional OpenAI-compatible proposal engine.

The LLM may choose an action and explain it. It cannot set risk, approve itself,
or execute anything. Parameters that affect mutations are re-derived from cluster
state by deterministic code, and every action still passes through the executor's
approval and dry-run gates.
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from .config import Settings
from .models import (
    ActionType,
    PlannedRemediation,
    RootCause,
    ServiceState,
)


class OpenAICompatiblePlanner:
    source = "llm"

    def __init__(
        self,
        settings: Settings,
        client: httpx.Client | None = None,
    ) -> None:
        self.settings = settings
        self._client = client
        self.last_error: str | None = None

    def available(self) -> bool:
        return self.settings.llm_available()

    def plan(
        self, cause: RootCause, service_state: ServiceState | None
    ) -> PlannedRemediation | None:
        self.last_error = None
        if not self.available():
            self.last_error = "LLM planner is not enabled or no API key is configured"
            return None
        try:
            payload = self._request(cause, service_state)
            action = ActionType(payload["action_type"])
            rationale = str(payload.get("rationale", "")).strip()
            if not rationale:
                raise ValueError("LLM response omitted rationale")
            return PlannedRemediation(
                cause_id=cause.id,
                service=cause.service,
                action_type=action,
                parameters=self._safe_parameters(action, service_state),
                rationale=rationale[:1000],
                source=self.source,
            )
        except Exception as exc:  # noqa: BLE001 - optional planner must degrade safely
            self.last_error = f"{type(exc).__name__}: {exc}"
            return None

    def _request(
        self, cause: RootCause, service_state: ServiceState | None
    ) -> dict[str, Any]:
        api_key = self.settings.openai_api_key
        if api_key is None:
            raise ValueError("OpenAI API key is not configured")
        state_summary = (
            service_state.model_dump(mode="json") if service_state else "unknown service"
        )
        evidence = [
            {"signal": item.signal, "value": item.value, "detail": item.detail}
            for item in cause.evidence
        ]
        prompt = {
            "task": "Choose exactly one remediation action for the ranked root cause.",
            "allowed_actions": [action.value for action in ActionType],
            "root_cause": {
                "service": cause.service,
                "type": cause.cause_type.value,
                "score": cause.score,
                "reasons": cause.reasons,
                "evidence": evidence,
            },
            "service_state": state_summary,
            "rules": [
                "Return strict JSON with keys action_type and rationale.",
                "Do not include risk, approval, or execution fields.",
                "Prefer the least invasive action that addresses the cause.",
            ],
        }
        request_body = {
            "model": self.settings.openai_model,
            "temperature": 0,
            "messages": [
                {
                    "role": "system",
                    "content": (
                        "You propose bounded remediation for a distributed-systems "
                        "agent. You never execute actions. Answer with JSON only."
                    ),
                },
                {"role": "user", "content": json.dumps(prompt, indent=2)},
            ],
        }
        headers = {
            "Authorization": f"Bearer {api_key.get_secret_value()}",
            "Content-Type": "application/json",
        }
        url = f"{self.settings.openai_base_url.rstrip('/')}/chat/completions"

        if self._client is not None:
            response = self._client.post(url, headers=headers, json=request_body)
        else:
            with httpx.Client(timeout=self.settings.llm_timeout_seconds) as client:
                response = client.post(url, headers=headers, json=request_body)
        response.raise_for_status()
        content = response.json()["choices"][0]["message"]["content"]
        return self._parse_json(content)

    @staticmethod
    def _parse_json(content: str) -> dict[str, Any]:
        text = content.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            text = "\n".join(lines[1:])
            if text.rstrip().endswith("```"):
                text = text.rstrip()[:-3]
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("LLM response did not contain a JSON object")
        parsed = json.loads(text[start : end + 1])
        if not isinstance(parsed, dict):
            raise ValueError("LLM response JSON must be an object")
        return parsed

    @staticmethod
    def _safe_parameters(
        action: ActionType, service_state: ServiceState | None
    ) -> dict[str, Any]:
        """Derive mutation parameters in trusted code, never from model output."""

        if action is ActionType.SCALE_SERVICE:
            current = service_state.replicas if service_state else 1
            return {"from_replicas": current, "to_replicas": min(20, max(current + 1, current * 2))}
        if action is ActionType.ROLLBACK_DEPLOYMENT:
            return {
                "from_version": service_state.version if service_state else None,
                "to_version": (
                    service_state.previous_version
                    if service_state and service_state.previous_version
                    else "previous"
                ),
            }
        if action is ActionType.RESTART_SERVICE:
            return {"grace_period_seconds": 30}
        if action is ActionType.ENABLE_CIRCUIT_BREAKER:
            return {"failure_threshold": 5, "cooldown_seconds": 30}
        return {}
