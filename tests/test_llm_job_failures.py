"""LLM queue tasks report failures without exposing provider exceptions."""

import asyncio
import traceback
from unittest.mock import AsyncMock

import pytest

from app.services import llm_service, task_queue

pytestmark = pytest.mark.parametrize(
    "task, kwargs, pipeline",
    [
        (
            task_queue.assess_response,
            {"response_id": 1, "inject_id": 2, "exercise_id": 3},
            "_run_llm_pipeline",
        ),
        (
            task_queue.generate_summary,
            {"exercise_id": 3, "requested_revision": "saved-revision"},
            "_run_summary_pipeline",
        ),
    ],
)


async def test_llm_task_failure_is_safe_for_queue_logs(task, kwargs, pipeline, monkeypatch, caplog):
    private = "synthetic-private-provider-detail"
    run = AsyncMock(side_effect=ValueError(private))
    monkeypatch.setattr(llm_service, pipeline, run)

    with pytest.raises(RuntimeError, match="pipeline failed") as caught:
        await task(**kwargs)

    run.assert_awaited_once()
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    assert private not in str(caught.value)
    assert private not in "".join(traceback.format_exception(caught.value))
    assert private not in caplog.text


async def test_llm_job_preserves_cancellation(task, kwargs, pipeline, monkeypatch):
    run = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(llm_service, pipeline, run)
    with pytest.raises(asyncio.CancelledError):
        await task(**kwargs)
    run.assert_awaited_once()


async def test_llm_job_skip_is_successful(task, kwargs, pipeline, monkeypatch):
    run = AsyncMock(return_value=None)
    monkeypatch.setattr(llm_service, pipeline, run)
    assert await task(**kwargs) is None
    run.assert_awaited_once()
