"""Worker deadlines and SDK retry policy, without real provider calls."""

import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.config import LLMProviderConfig
from app.services import llm_service
from app.services.llm.anthropic_provider import AnthropicFamilyAdapter
from app.services.llm.openai_provider import OpenAICompatAdapter


async def test_worker_deadline_cancels_one_pending_completion(monkeypatch):
    assert llm_service.COMPLETION_TIMEOUT_SECONDS == 60
    # A zero deadline fires on the next event loop turn.
    monkeypatch.setattr(llm_service, "COMPLETION_TIMEOUT_SECONDS", 0)
    pending = asyncio.get_running_loop().create_future()

    async def stalled(*args):
        return await pending

    provider = SimpleNamespace(complete=AsyncMock(side_effect=stalled))
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            await llm_service._call(provider, "system", "context", "prompt")
    provider.complete.assert_awaited_once()
    assert pending.cancelled()


async def test_worker_preserves_cancellation():
    provider = SimpleNamespace(complete=AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await llm_service._call(provider, "system", "context", "prompt")
    provider.complete.assert_awaited_once()


@pytest.mark.parametrize(
    "adapter, sdk, backend, constructor",
    [
        (OpenAICompatAdapter, "openai", "api", "AsyncOpenAI"),
        (AnthropicFamilyAdapter, "anthropic", "api", "AsyncAnthropic"),
        (AnthropicFamilyAdapter, "anthropic", "bedrock", "AsyncAnthropicBedrock"),
    ],
)
def test_sdk_has_a_timeout_and_no_internal_retries(monkeypatch, adapter, sdk, backend, constructor):
    build = Mock()
    monkeypatch.setitem(sys.modules, sdk, SimpleNamespace(**{constructor: build}))
    cfg = LLMProviderConfig(
        key=sdk, display_name=sdk, adapter=sdk, model="test", backend=backend
    )
    provider = adapter(cfg)
    monkeypatch.setattr(provider, "_http_client", lambda: None)
    provider._get_client()
    build.assert_called_once()
    assert build.call_args.kwargs["timeout"] == 60
    assert build.call_args.kwargs["max_retries"] == 0
