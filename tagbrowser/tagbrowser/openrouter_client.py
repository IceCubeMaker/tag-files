from __future__ import annotations

import os

import httpx

from .tagger import TaggerError

# OpenRouter re-exposes TypeSafe's Jev decision engine through its Decisions
# API. Unlike the rest of OpenRouter (chat completions), this endpoint takes
# typed questions and returns calibrated probabilities -- the same noul/choice/
# score shape TypeSafe's own API uses, so this client mirrors JevClient.
API_URL = "https://openrouter.ai/api/alpha/decisions"
DEFAULT_MODEL = "~typesafe/jev-latest"


class OpenRouterJevClient:
    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        api_key: str | None = None,
        referer: str | None = None,
        title: str = "tagbrowser",
    ):
        self.model = model or DEFAULT_MODEL
        self.api_key = api_key or os.environ.get("OPENROUTER_API_KEY")
        if not self.api_key:
            raise TaggerError(
                "No OpenRouter API key found. Set OPENROUTER_API_KEY or save one "
                "with `tagbrowser set-openrouter-key <key>`."
            )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        # Optional leaderboard headers.
        if referer:
            headers["HTTP-Referer"] = referer
        if title:
            headers["X-Title"] = title
        self._client = httpx.AsyncClient(headers=headers, timeout=60.0)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def score_tags(self, state: str | dict, tags: list[tuple[str, str]]) -> dict[str, float]:
        """Ask one noul (yes/no probability) question per tag in a single call.

        `tags` is a list of (name, description) pairs. Returns {tag_name: probability}.
        """
        if not tags:
            return {}
        questions = {
            name: {
                "type": "noul",
                "instructions": f"This file matches the tag '{name}': {description}",
            }
            for name, description in tags
        }
        body = {"model": self.model, "state": state, "questions": questions}
        resp = await self._client.post(API_URL, json=body)
        if resp.status_code == 429:
            raise TaggerError("rate_limited")
        if resp.status_code >= 400:
            raise TaggerError(f"OpenRouter decisions API error {resp.status_code}: {resp.text[:300]}")
        data = resp.json()
        answers = data.get("answers", {})
        return {
            name: float(answers[name]["noul"])
            for name in questions
            if name in answers and "noul" in answers[name]
        }
