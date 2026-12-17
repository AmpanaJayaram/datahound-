"""Pluggable LLM providers. Everything works with no LLM at all.

Choose with ``DATAHOUND_LLM`` (see ``.env.example``):

* ``none`` (default) — deterministic templates; no network, no key, fully reproducible.
* ``anthropic`` — Claude through the official ``anthropic`` SDK (``pip install .[anthropic]``).
* ``openai`` — any OpenAI-compatible ``/chat/completions`` endpoint: OpenAI, Groq, a local
  Ollama server (``OPENAI_BASE_URL=http://localhost:11434/v1``), or GitHub Models
  (``OPENAI_BASE_URL=https://models.github.ai/inference`` with a GitHub token).

The LLM is only ever asked to *write prose about numbers the pipeline computed*. A
separate critic agent checks every number in that prose against the computed facts.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Protocol

import httpx


class LLMUnavailable(RuntimeError):
    pass


class LLM(Protocol):
    name: str

    async def complete(self, system: str, prompt: str, max_tokens: int = 2000) -> str: ...


@dataclass
class NullLLM:
    name: str = "none"

    async def complete(self, system: str, prompt: str, max_tokens: int = 2000) -> str:
        raise LLMUnavailable("no LLM configured (DATAHOUND_LLM=none)")


@dataclass
class AnthropicLLM:
    model: str = "claude-opus-5-5"
    effort: str = "low"
    name: str = "anthropic"

    async def complete(self, system: str, prompt: str, max_tokens: int = 2000) -> str:
        try:
            import anthropic
        except ImportError as exc:  # pragma: no cover - optional extra
            raise LLMUnavailable("pip install 'datahound[anthropic]'") from exc

        def _call() -> str:
            client = anthropic.Anthropic()
            resp = client.beta.messages.create(
                model=self.model,
                max_tokens=max(max_tokens, 4000),
                system=system,
                output_config={"effort": self.effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                messages=[{"role": "user", "content": prompt}],
            )
            if resp.stop_reason == "refusal":
                raise LLMUnavailable("model declined the request")
            return "".join(b.text for b in resp.content if b.type == "text").strip()

        try:
            return await asyncio.to_thread(_call)
        except anthropic.APIError as exc:
            raise LLMUnavailable(f"Anthropic API error: {type(exc).__name__}") from exc


@dataclass
class OpenAICompatLLM:
    base_url: str
    api_key: str
    model: str
    name: str = "openai"
    timeout: float = 120.0

    async def complete(self, system: str, prompt: str, max_tokens: int = 2000) -> str:
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            try:
                resp = await client.post(
                    f"{self.base_url.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {self.api_key}"} if self.api_key else {},
                    json={
                        "model": self.model,
                        "max_tokens": max_tokens,
                        "temperature": 0.2,
                        "messages": [
                            {"role": "system", "content": system},
                            {"role": "user", "content": prompt},
                        ],
                    },
                )
            except httpx.HTTPError as exc:
                raise LLMUnavailable(f"LLM endpoint unreachable: {type(exc).__name__}") from exc
            if resp.status_code >= 400:
                raise LLMUnavailable(f"LLM endpoint returned HTTP {resp.status_code}")
            data = resp.json()
            return str(data["choices"][0]["message"]["content"]).strip()


def llm_from_env(env: dict[str, str] | None = None) -> LLM:
    env = dict(os.environ if env is None else env)
    provider = env.get("DATAHOUND_LLM", "none").lower()
    if provider == "none":
        return NullLLM()
    if provider == "anthropic":
        return AnthropicLLM(model=env.get("DATAHOUND_LLM_MODEL", "claude-opus-5-5"))
    if provider in ("openai", "ollama", "github"):
        defaults = {
            "openai": ("https://api.openai.com/v1", env.get("OPENAI_API_KEY", "")),
            "ollama": ("http://localhost:11434/v1", ""),
            "github": ("https://models.github.ai/inference", env.get("GITHUB_TOKEN", "")),
        }[provider]
        model = env.get("DATAHOUND_LLM_MODEL")
        if not model:
            raise LLMUnavailable(f"set DATAHOUND_LLM_MODEL for provider {provider!r}")
        return OpenAICompatLLM(
            base_url=env.get("OPENAI_BASE_URL", defaults[0]),
            api_key=env.get("OPENAI_API_KEY", defaults[1]) or defaults[1],
            model=model,
            name=provider,
        )
    raise LLMUnavailable(f"unknown DATAHOUND_LLM provider {provider!r}")
