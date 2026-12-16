"""Execution brain: turns one spoken intent into an agent node draft.

The brain takes a snapshot and an LLM client; it never reads project files,
runs commands, or touches Git. Its one product is a ``DraftPlan`` whose core
field is ``prompt_draft``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from .prompts import execution_prompt

CategoryName = Literal["planning", "regular", "review"]


class LLMClient(Protocol):
    async def complete(
        self, messages: list[dict[str, str]], *, model: str | None = None
    ) -> str: ...


@dataclass
class DraftPlan:
    prompt_draft: str
    motivation: str = ""
    category: CategoryName = "regular"
    target_node_id: str | None = None
    scheduled_deps: list[str] = field(default_factory=list)
    model_preset_id: str | None = None


class ExecutorBrain:
    """API-model tool loop reduced to a single structured decision."""

    def __init__(self, client: LLMClient, *, model: str | None = None) -> None:
        self.client = client
        self.model = model
        self.system_prompt = execution_prompt()

    async def plan(
        self,
        *,
        intent: str,
        project_id: str,
        lane_id: str,
        category: CategoryName = "regular",
        selected_node_ids: list[str] | None = None,
        include_visual: bool = False,
        snapshot: dict[str, Any] | None = None,
    ) -> DraftPlan:
        user_payload = {
            "project_id": project_id,
            "lane_id": lane_id,
            "requested_category": category,
            "selected_node_ids": selected_node_ids or [],
            "include_visual": include_visual,
            "snapshot": snapshot or {},
            "intent": intent,
        }
        raw = await self.client.complete(
            [
                {"role": "system", "content": self.system_prompt},
                {
                    "role": "user",
                    "content": json.dumps(user_payload, ensure_ascii=False),
                },
            ],
            model=self.model,
        )
        return self._parse(raw, fallback_category=category)

    def _parse(self, raw: str, *, fallback_category: CategoryName) -> DraftPlan:
        text = raw.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if lines and lines[0].startswith("```"):
                lines = lines[1:]
            if lines and lines[-1].strip() == "```":
                lines = lines[:-1]
            text = "\n".join(lines)
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError("execution brain returned invalid JSON") from exc
        if not isinstance(payload, dict):
            raise ValueError("execution brain response must be a JSON object")
        prompt_draft = payload.get("prompt_draft")
        if not isinstance(prompt_draft, str) or not prompt_draft.strip():
            raise ValueError("execution brain response requires a non-empty prompt_draft")
        category = payload.get("category", fallback_category)
        if category not in ("regular", "planning", "review"):
            raise ValueError(f"invalid category: {category!r}")
        # Never let the model silently escalate to planning via a stray field.
        if fallback_category == "regular" and category == "planning":
            category = "regular"
        deps = payload.get("scheduled_deps") or []
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            raise ValueError("scheduled_deps must be a list of node ids")
        target = payload.get("target_node_id")
        if target is not None and not isinstance(target, str):
            raise ValueError("target_node_id must be a string or null")
        motivation = payload.get("motivation") or ""
        if not isinstance(motivation, str):
            raise ValueError("motivation must be a string")
        return DraftPlan(
            prompt_draft=prompt_draft.strip(),
            motivation=motivation.strip() or prompt_draft.strip().split("\n", 1)[0][:80],
            category=category,
            target_node_id=target,
            scheduled_deps=deps,
        )
