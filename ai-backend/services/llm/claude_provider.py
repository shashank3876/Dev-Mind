# Anthropic Claude LLM provider with prompt-cache breakpoints.
import logging
import os
from typing import Any, AsyncGenerator, Optional

import anthropic

from services.llm.base import LLMProvider, prompt_cache_enabled
from services.secrets import get_secret

DEFAULT_MODEL = "claude-sonnet-4-5"
logger = logging.getLogger("devmind-api")


class ClaudeProvider(LLMProvider):
    name = "claude"

    def __init__(self) -> None:
        api_key = get_secret("ANTHROPIC_API_KEY")
        if not api_key:
            raise ValueError("ANTHROPIC_API_KEY is not set")
        self._client = anthropic.AsyncAnthropic(api_key=api_key)
        self._model = os.environ.get("CLAUDE_MODEL", DEFAULT_MODEL)

    def _default_system(self, system: str, *, reviewer: bool = False) -> str:
        if system:
            return system
        if reviewer:
            return "You are DevMind, an expert AI code reviewer."
        return "You are DevMind, an expert AI code reviewer and developer assistant."

    def _build_system(
        self,
        system: str,
        system_extra: str,
        *,
        use_cache: bool,
        reviewer: bool = False,
    ) -> str | list[dict[str, Any]]:
        text = self._default_system(system, reviewer=reviewer)
        extra = (system_extra or "").strip()
        if not use_cache and not extra:
            return text

        blocks: list[dict[str, Any]] = [{"type": "text", "text": text}]
        if use_cache:
            blocks[0]["cache_control"] = {"type": "ephemeral"}
        if extra:
            blocks.append({"type": "text", "text": extra})
        return blocks

    def _prepare_messages(
        self,
        messages: list[dict],
        *,
        use_cache: bool,
    ) -> list[dict[str, Any]]:
        """Copy messages; optionally mark the last prior turn for cache reuse."""
        if not messages:
            return []

        prepared: list[dict[str, Any]] = []
        for msg in messages:
            prepared.append({"role": msg["role"], "content": msg["content"]})

        if not use_cache or len(prepared) < 2:
            return prepared

        # Cache everything up through the previous turn (exclude newest user message).
        breakpoint_idx = len(prepared) - 2
        prior = prepared[breakpoint_idx]
        content = prior["content"]
        if isinstance(content, str):
            prior["content"] = [
                {
                    "type": "text",
                    "text": content,
                    "cache_control": {"type": "ephemeral"},
                }
            ]
        elif isinstance(content, list) and content:
            last = dict(content[-1])
            last["cache_control"] = {"type": "ephemeral"}
            prior["content"] = [*content[:-1], last]
        return prepared

    def _log_cache_usage(self, usage: Any) -> None:
        if usage is None:
            return
        created = getattr(usage, "cache_creation_input_tokens", None) or 0
        read = getattr(usage, "cache_read_input_tokens", None) or 0
        if created or read:
            logger.info(
                "claude prompt cache: creation=%s read=%s",
                created,
                read,
            )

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
        system_param = self._build_system(system, system_extra, use_cache=use_cache)
        api_messages = self._prepare_messages(messages, use_cache=use_cache)

        async with self._client.messages.stream(
            model=self._model,
            max_tokens=max_output_tokens,
            system=system_param,
            messages=api_messages,
        ) as stream:
            async for text in stream.text_stream:
                yield text
            try:
                final = await stream.get_final_message()
                self._log_cache_usage(getattr(final, "usage", None))
            except Exception:
                pass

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
        system_param = self._build_system(
            system, system_extra, use_cache=use_cache, reviewer=True
        )
        api_messages = self._prepare_messages(messages, use_cache=use_cache)

        resp = await self._client.messages.create(
            model=self._model,
            max_tokens=max_output_tokens,
            system=system_param,
            messages=api_messages,
        )
        self._log_cache_usage(getattr(resp, "usage", None))
        return resp.content[0].text


_client: Optional[ClaudeProvider] = None


def get_claude_provider() -> ClaudeProvider:
    global _client
    if _client is None:
        _client = ClaudeProvider()
    return _client
