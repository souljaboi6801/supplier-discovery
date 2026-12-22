"""LLM gateway: one place for model choice, fallback, retries, max_tokens and a daily cost cap.

Chain: Groq gpt-oss-20b -> Groq gpt-oss-120b. (Gemini backup: add when GOOGLE_API_KEY is set.)
The LLM never produces prices, stock, MOQ or lead times (CLAUDE.md rule 1).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, TypeVar

from pydantic import BaseModel

from supplier_agent.config import Settings, get_settings

log = logging.getLogger(__name__)
T = TypeVar("T", bound=BaseModel)

# USD per 1M tokens (input, output). Approximate Groq list prices; update if they change.
PRICES = {
    "openai/gpt-oss-20b": (0.075, 0.30),
    "openai/gpt-oss-120b": (0.15, 0.60),
}
CHAIN = ["openai/gpt-oss-20b", "openai/gpt-oss-120b"]


class BudgetExceededError(RuntimeError):
    pass


class LLMUnavailableError(RuntimeError):
    pass


@dataclass
class Budget:
    """Daily spend in USD, per process. Refuses calls once the cap is reached."""

    limit_usd: float
    spent_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    day: date = field(default_factory=lambda: datetime.now(UTC).date())

    def check(self) -> None:
        today = datetime.now(UTC).date()
        if today != self.day:
            self.day, self.spent_usd = today, 0.0
        if self.spent_usd >= self.limit_usd:
            raise BudgetExceededError(f"daily LLM budget of ${self.limit_usd:.2f} reached")

    def add(self, model: str, usage: dict[str, Any] | None) -> None:
        if not usage:
            return
        p_in, p_out = PRICES.get(model, (1.0, 4.0))  # unknown model: assume expensive
        tin, tout = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
        self.input_tokens += tin
        self.output_tokens += tout
        self.spent_usd += (tin * p_in + tout * p_out) / 1e6


class LLMGateway:
    def __init__(self, settings: Settings | None = None, chain: list[str] | None = None, budget: Budget | None = None):
        self.settings = settings or get_settings()
        self.chain = chain or CHAIN
        self.budget = budget or Budget(self.settings.daily_llm_budget_usd)

    def _chat(self, model: str, max_tokens: int):
        from langchain_groq import ChatGroq

        self.settings.require("groq_api_key")
        return ChatGroq(
            model=model,
            api_key=self.settings.groq_api_key,  # SecretStr: never printed
            temperature=0,
            max_tokens=max_tokens,
            max_retries=2,
            reasoning_effort="low",
        )

    async def structured(self, schema: type[T], messages: list[tuple[str, str]], max_tokens: int = 2000) -> T:
        """Structured output with fallback through the chain. Raises if every model fails."""
        failures = []
        for model in self.chain:
            self.budget.check()
            runnable = self._chat(model, max_tokens).with_structured_output(
                schema, method="json_schema", strict=True, include_raw=True
            )
            try:
                out = await runnable.ainvoke(messages)
            except Exception as e:  # noqa: BLE001  (network, rate limit, provider errors)
                status = getattr(e, "status_code", None)  # HTTP status only: messages may echo the request
                why = f"{type(e).__name__}{f' {status}' if status else ''}"
                failures.append(f"{model}: {why}")
                log.warning("LLM %s failed (%s); trying next", model, why)
                continue
            self.budget.add(model, getattr(out["raw"], "usage_metadata", None))
            if out.get("parsed") is not None:
                return out["parsed"]
            failures.append(f"{model}: could not parse output")
        raise LLMUnavailableError("; ".join(failures))
