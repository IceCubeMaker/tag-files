from __future__ import annotations

import os

import httpx

from .tagger import TaggerError

API_URL = (
    os.environ.get("TAGBROWSER_JEV_URL")
    or os.environ.get("TYPESAFE_URL")
    or "https://api.typesafe.ai/v1/systemone"
)
FALLBACK_URL = os.environ.get("TAGBROWSER_JEV_FALLBACK_URL") or ""
DEFAULT_MODEL = (
    os.environ.get("TAGBROWSER_JEV_MODEL")
    or os.environ.get("TYPESAFE_MODEL")
    or "jev-latest"
)
FALLBACK_MODEL = os.environ.get("TAGBROWSER_JEV_FALLBACK_MODEL") or "jev-latest"


def _hosted(url: str) -> bool:
    return "typesafe.ai" in url


# Historical name; kept as an alias so older imports keep working. The shared
# base is TaggerError, which indexer.py catches for every backend.
JevError = TaggerError


class JevClient:
    def __init__(self, model: str | None = None, api_key: str | None = None):
        self.model = model or DEFAULT_MODEL
        self.api_key = api_key or os.environ.get("TYPESAFE_API_KEY")
        if not self.api_key and _hosted(API_URL):
            raise JevError(
                "No API key found. Set the TYPESAFE_API_KEY environment variable."
            )
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        self._client = httpx.AsyncClient(headers=headers, timeout=30.0)
        self._fallback_url = (
            FALLBACK_URL if FALLBACK_URL and FALLBACK_URL != API_URL else ""
        )

    async def _post(self, url: str, body: dict) -> dict:
        resp = await self._client.post(url, json=body)
        if resp.status_code == 429:
            raise JevError("rate_limited")
        if resp.status_code >= 400:
            raise JevError(f"Jev API error {resp.status_code}: {resp.text[:300]}")
        return resp.json()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def score_tags(
        self, state: str | dict, tags: list[tuple[str, str]]
    ) -> dict[str, float]:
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
        body = {"state": state, "model": self.model, "questions": questions}
        try:
            data = await self._post(API_URL, body)
        except (JevError, httpx.HTTPError):
            if not self._fallback_url:
                raise
            body["model"] = FALLBACK_MODEL
            data = await self._post(self._fallback_url, body)
        answers = data.get("answers", {})
        return {
            name: float(answers[name]["noul"]) for name in questions if name in answers
        }
