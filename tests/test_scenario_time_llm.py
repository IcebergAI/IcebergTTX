"""Inspect scenario time at the offline provider boundary (#328)."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.communication import CommDirection, Communication
from app.models.exercise import Exercise
from app.models.inject import Inject, InjectState
from app.models.response import Response
from app.models.user import User
from app.schemas.scenario_json import ScenarioDefinition
from app.services import llm_service


@pytest.mark.parametrize("offset", [None, 0])
async def test_assessment_uses_only_the_answered_inject_time(
    session: AsyncSession,
    active_exercise: Exercise,
    participant: User,
    sample_definition: ScenarioDefinition,
    offset: int | None,
):
    assert active_exercise.id is not None and participant.id is not None
    inject = Inject(
        exercise_id=active_exercise.id,
        title="Initial briefing",
        content="What is your first decision?",
        created_during_run=True,
        state=InjectState.released,
        released_at=datetime.now(UTC),
        scenario_time_offset_minutes=offset,
        release_offset_minutes=37,
    )
    session.add(inject)
    await session.flush()
    assert inject.id is not None
    response = Response(
        exercise_id=active_exercise.id,
        inject_id=inject.id,
        user_id=participant.id,
        content="Notify the team.",
    )
    session.add(response)
    await session.commit()
    sample_definition.injects[1].scenario_time_offset_minutes = 240
    provider = MagicMock(llm_model_label="offline")
    provider.complete = AsyncMock(return_value='{"assessment_text":"Clear response."}')
    with patch.object(llm_service, "active_provider", return_value=provider):
        await llm_service.assess_response(session, response, inject, sample_definition)

    provider.complete.assert_awaited_once()
    _, cached, prompt, _ = provider.complete.await_args.args
    assert "T+37m" not in cached + prompt
    assert "T+4h" not in cached + prompt
    if offset is None:
        assert cached == llm_service._build_context(inject, sample_definition, response)[0]
        assert "Scenario T" not in cached + prompt
    else:
        assert "Scenario T+0m" in cached


async def test_summary_keeps_real_release_order_and_omits_pending_time(
    session: AsyncSession, active_exercise: Exercise
):
    exercise_id = active_exercise.id
    assert exercise_id is not None
    now = datetime.now(UTC)

    def brief(title: str, offset: int | None, minute: int | None) -> Inject:
        return Inject(
            exercise_id=exercise_id,
            title=title,
            content="Synthetic briefing",
            created_during_run=True,
            scenario_time_offset_minutes=offset,
            state=InjectState.pending if minute is None else InjectState.released,
            released_at=None if minute is None else now + timedelta(minutes=minute),
        )

    first = brief("Press call", 185, 0)
    session.add_all([
        brief("Pending detail", 420, None),
        brief("Backstory", -2880, 1),
        first,
        brief("Unlabelled", None, 2),
        brief("Start", 0, 3),
    ])
    await session.flush()
    session.add(
        Communication(
            exercise_id=exercise_id,
            triggered_by_inject_id=first.id,
            direction=CommDirection.inbound,
            subject="Request for comment",
            body="Please respond.",
            created_during_run=True,
        )
    )
    await session.commit()
    provider = MagicMock(llm_model_label="offline")
    provider.complete = AsyncMock(return_value="Summary.")
    with patch.object(llm_service, "active_provider", return_value=provider):
        await llm_service.generate_executive_summary(session, exercise_id)

    provider.complete.assert_awaited_once()
    _, cached, prompt, _ = provider.complete.await_args.args
    assert "Pending detail" not in cached + prompt
    assert "T+7h" not in cached + prompt
    assert "Scenario T" not in cached
    assert prompt.index("Scenario T+3h 05m") < prompt.index("Scenario T-48h")
    assert "Inject 'Unlabelled':" in prompt
    assert "Inject 'Start' [Scenario T+0m" in prompt
    assert "Request for comment [Scenario T+3h 05m" in prompt
