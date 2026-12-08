# Unit tests for Claude / OpenAI prompt-cache request shaping.
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from services.llm.base import prompt_cache_enabled
from services.llm.claude_provider import ClaudeProvider
from services.llm.openai_provider import OpenAIProvider


def test_prompt_cache_enabled_env(monkeypatch):
    monkeypatch.delenv("PROMPT_CACHE_ENABLED", raising=False)
    assert prompt_cache_enabled() is True
    assert prompt_cache_enabled(True) is True
    assert prompt_cache_enabled(False) is False

    monkeypatch.setenv("PROMPT_CACHE_ENABLED", "false")
    assert prompt_cache_enabled() is False
    assert prompt_cache_enabled(True) is True

    monkeypatch.setenv("PROMPT_CACHE_ENABLED", "off")
    assert prompt_cache_enabled() is False


def _claude_provider(monkeypatch) -> ClaudeProvider:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    with patch("services.llm.claude_provider.anthropic.AsyncAnthropic") as cls:
        client = MagicMock()
        cls.return_value = client
        provider = ClaudeProvider()
        provider._client = client
        return provider


@pytest.mark.asyncio
async def test_claude_system_cache_control_and_extra(monkeypatch):
    provider = _claude_provider(monkeypatch)

    final = SimpleNamespace(
        usage=SimpleNamespace(cache_creation_input_tokens=100, cache_read_input_tokens=0)
    )
    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=stream_cm)
    stream_cm.__aexit__ = AsyncMock(return_value=None)

    async def _text_stream():
        yield "hi"
        return

    stream_cm.text_stream = _text_stream()
    stream_cm.get_final_message = AsyncMock(return_value=final)
    provider._client.messages.stream = MagicMock(return_value=stream_cm)

    tokens = []
    async for t in provider.stream_response(
        [{"role": "user", "content": "hello"}],
        system="STABLE SYSTEM",
        system_extra="Relevant context:\nchunk",
        prompt_cache=True,
    ):
        tokens.append(t)

    assert tokens == ["hi"]
    kwargs = provider._client.messages.stream.call_args.kwargs
    system = kwargs["system"]
    assert isinstance(system, list)
    assert system[0]["text"] == "STABLE SYSTEM"
    assert system[0]["cache_control"] == {"type": "ephemeral"}
    assert system[1]["text"] == "Relevant context:\nchunk"
    assert "cache_control" not in system[1]


@pytest.mark.asyncio
async def test_claude_history_cache_breakpoint(monkeypatch):
    provider = _claude_provider(monkeypatch)

    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=stream_cm)
    stream_cm.__aexit__ = AsyncMock(return_value=None)

    async def _text_stream():
        if False:
            yield ""  # pragma: no cover
        return

    stream_cm.text_stream = _text_stream()
    stream_cm.get_final_message = AsyncMock(
        return_value=SimpleNamespace(usage=SimpleNamespace())
    )
    provider._client.messages.stream = MagicMock(return_value=stream_cm)

    history = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]
    async for _ in provider.stream_response(history, system="SYS", prompt_cache=True):
        pass

    msgs = provider._client.messages.stream.call_args.kwargs["messages"]
    assert msgs[0]["content"] == "first"
    assert isinstance(msgs[1]["content"], list)
    assert msgs[1]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert msgs[2]["content"] == "second"


@pytest.mark.asyncio
async def test_claude_cache_disabled_plain_system(monkeypatch):
    provider = _claude_provider(monkeypatch)
    monkeypatch.setenv("PROMPT_CACHE_ENABLED", "false")

    stream_cm = MagicMock()
    stream_cm.__aenter__ = AsyncMock(return_value=stream_cm)
    stream_cm.__aexit__ = AsyncMock(return_value=None)

    async def _text_stream():
        if False:
            yield ""  # pragma: no cover
        return

    stream_cm.text_stream = _text_stream()
    stream_cm.get_final_message = AsyncMock(return_value=SimpleNamespace(usage=None))
    provider._client.messages.stream = MagicMock(return_value=stream_cm)

    async for _ in provider.stream_response(
        [{"role": "user", "content": "hi"}],
        system="SYS ONLY",
        prompt_cache=None,
    ):
        pass

    kwargs = provider._client.messages.stream.call_args.kwargs
    assert kwargs["system"] == "SYS ONLY"
    assert kwargs["messages"][0]["content"] == "hi"


def _openai_provider(monkeypatch, *, supports_key: bool = True) -> OpenAIProvider:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    with patch("services.llm.openai_provider.AsyncOpenAI") as cls:
        client = MagicMock()
        cls.return_value = client
        # Pretend create accepts prompt_cache_key when requested
        if supports_key:
            sig_params = {"prompt_cache_key": inspect_param()}
        else:
            sig_params = {}

        with patch(
            "services.llm.openai_provider.inspect.signature",
            return_value=SimpleNamespace(parameters=sig_params),
        ):
            provider = OpenAIProvider()
        provider._client = client
        provider._supports_prompt_cache_key = supports_key
        return provider


def inspect_param():
    return MagicMock()


@pytest.mark.asyncio
async def test_openai_system_ordering_and_cache_key(monkeypatch):
    provider = _openai_provider(monkeypatch, supports_key=True)

    async def fake_stream(**_kwargs):
        chunk = MagicMock()
        chunk.choices = [MagicMock(delta=MagicMock(content="ok"))]
        yield chunk

    provider._client.chat.completions.create = AsyncMock(side_effect=fake_stream)

    tokens = []
    async for t in provider.stream_response(
        [{"role": "user", "content": "q"}],
        system="BASE",
        system_extra="EXTRA RAG",
        prompt_cache=True,
    ):
        tokens.append(t)

    assert tokens == ["ok"]
    kwargs = provider._client.chat.completions.create.call_args.kwargs
    msgs = kwargs["messages"]
    assert msgs[0] == {"role": "system", "content": "BASE"}
    assert msgs[1] == {"role": "system", "content": "EXTRA RAG"}
    assert msgs[2] == {"role": "user", "content": "q"}
    assert kwargs["prompt_cache_key"] == "devmind"


@pytest.mark.asyncio
async def test_openai_cache_disabled_skips_key(monkeypatch):
    provider = _openai_provider(monkeypatch, supports_key=True)

    resp = MagicMock()
    resp.choices = [MagicMock(message=MagicMock(content="done"))]
    resp.usage = SimpleNamespace(
        prompt_tokens_details=SimpleNamespace(cached_tokens=42)
    )
    provider._client.chat.completions.create = AsyncMock(return_value=resp)

    out = await provider.one_shot(
        [{"role": "user", "content": "q"}],
        system="BASE",
        prompt_cache=False,
    )
    assert out == "done"
    kwargs = provider._client.chat.completions.create.call_args.kwargs
    assert "prompt_cache_key" not in kwargs
