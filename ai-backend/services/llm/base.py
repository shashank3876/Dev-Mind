# Abstract LLM provider interface shared by Claude, Gemini, OpenAI, etc.
import os
from abc import ABC, abstractmethod
from typing import AsyncGenerator, Optional


def prompt_cache_enabled(override: Optional[bool] = None) -> bool:
    """Resolve whether prompt caching is on. Explicit override wins over env."""
    if override is not None:
        return override
    raw = os.environ.get("PROMPT_CACHE_ENABLED", "true").strip().lower()
    return raw not in ("0", "false", "no", "off")


class LLMProvider(ABC):
    name: str

    @abstractmethod
    async def stream_response(
        self,
        messages: list[dict],
        system: str = "",
        max_output_tokens: int = 2048,
        *,
        system_extra: str = "",
        prompt_cache: Optional[bool] = None,
    ) -> AsyncGenerator[str, None]:
        ...

    @abstractmethod
    async def one_shot(
        self,
        messages: list[dict],
        system: str = "",
        max_output_tokens: int = 4096,
        *,
        system_extra: str = "",
        prompt_cache: Optional[bool] = None,
    ) -> str:
        ...
