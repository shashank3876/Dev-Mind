# OpenAI LLM provider with automatic prefix caching support.
import inspect
import logging
import os
from typing import Any, AsyncGenerator, Optional

from openai import AsyncOpenAI

from services.llm.base import LLMProvider, prompt_cache_enabled
from services.secrets import get_secret

DEFAULT_MODEL = "gpt-4o-mini"
logger = logging.getLogger("devmind-api")


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(self) -> None:
        api_key = get_secret("OPENAI_API_KEY")
        if not api_key:
            raise ValueError("OPENAI_API_KEY is not set")
        self._client = AsyncOpenAI(api_key=api_key)
        self._model = os.environ.get("OPENAI_MODEL", DEFAULT_MODEL)
        self._supports_prompt_cache_key = self._detect_prompt_cache_key()

    def _detect_prompt_cache_key(self) -> bool:
        try:
            params = inspect.signature(self._client.chat.completions.create).parameters
            return "prompt_cache_key" in params
        except (TypeError, ValueError):
            return False

    def _default_system(self, system: str, *, reviewer: bool = False) -> str:
        if system:
            return system
        if reviewer:
            return "You are DevMind, an expert AI code reviewer."
        return "You are DevMind, an expert AI code reviewer and developer assistant."

    def _to_messages(
        self,
        messages: list[dict],
        system: str,
        system_extra: str = "",
        *,
        reviewer: bool = False,
    ) -> list[dict]:
        out: list[dict] = [
            {
                "role": "system",
                "content": self._default_system(system, reviewer=reviewer),
            }
        ]
        extra = (system_extra or "").strip()
        if extra:
            out.append({"role": "system", "content": extra})
        out.extend({"role": m["role"], "content": m["content"]} for m in messages)
        return out

    def _create_kwargs(self, *, use_cache: bool) -> dict[str, Any]:
        if use_cache and self._supports_prompt_cache_key:
            return {"prompt_cache_key": "devmind"}
        return {}

    def _log_cache_usage(self, usage: Any) -> None:
        if usage is None:
            return
        details = getattr(usage, "prompt_tokens_details", None)
        cached = getattr(details, "cached_tokens", None) if details else None
        if cached:
            logger.info("openai prompt cache: cached_tokens=%s", cached)

    async def stream_response(
        self,
        messages: list[dict],
        system: str = "",
        max_output_tokens: int = 2048,
        *,
        system_extra: str = "",
        prompt_cache: Optional[bool] = None,
    ) -> AsyncGenerator[str, None]:
        use_cache = prompt_cache_enabled(prompt_cache)
        stream = await self._client.chat.completions.create(
            model=self._model,
            messages=self._to_messages(messages, system, system_extra),
            max_tokens=max_output_tokens,
            stream=True,
            **self._create_kwargs(use_cache=use_cache),
        )
        async for chunk in stream:
            delta = chunk.choices[0].delta.content if chunk.choices else None
            if delta:
                yield delta

    async def one_shot(
        self,
        messages: list[dict],
        system: str = "",
        max_output_tokens: int = 4096,
        *,
        system_extra: str = "",
        prompt_cache: Optional[bool] = None,
    ) -> str:
        use_cache = prompt_cache_enabled(prompt_cache)
        resp = await self._client.chat.completions.create(
            model=self._model,
            messages=self._to_messages(
                messages, system, system_extra, reviewer=True
            ),
            max_tokens=max_output_tokens,
            temperature=0.2,
            **self._create_kwargs(use_cache=use_cache),
        )
        self._log_cache_usage(getattr(resp, "usage", None))
        return resp.choices[0].message.content or ""


_client: Optional[OpenAIProvider] = None


def get_openai_provider() -> OpenAIProvider:
    global _client
    if _client is None:
        _client = OpenAIProvider()
    return _client
