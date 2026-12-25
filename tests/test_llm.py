"""Tests for the LLM pipeline (assess_response, suggest_inject, suggested-injects CRUD).

The active AI provider is mocked at the ``active_provider`` seam — no provider SDK
is constructed and no real network requests are made. Per-provider adapter/config
behaviour is covered in test_llm_providers.py.
"""
import json
from unittest.mock import ANY, AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise
from app.models.user import User
from app.services import task_queue


def test_provider_json_boundary_rejects_non_objects_and_invalid_fields():
    from app.services.llm_service import AssessmentOutput, SuggestedInjectOutput, _parse_json

    fallback = {"assessment_text": "fallback"}
    assert _parse_json("[]", fallback) == fallback
    assert _parse_json("null", fallback) == fallback
    assert _parse_json("not json", fallback) == fallback
    with pytest.raises(ValueError):
        AssessmentOutput.model_validate({"assessment_text": "x", "decision_quality": "invalid"})
    with pytest.raises(ValueError):
        SuggestedInjectOutput.model_validate(
            {"title": "x", "content": "y", "unexpected": "field"}
        )


# ── Helpers ───────────────────────────────────────────────────────────────────

async def _first_released_inject_id(client: AsyncClient, token: str, exercise_id: int) -> int:
    injects = (await client.get(
        f"/api/exercises/{exercise_id}/injects",
        headers={"Authorization": f"Bearer {token}"},
    )).json()
    pending = next(i for i in injects if i["state"] == "pending")
    released = (await client.post(
        f"/api/exercises/{exercise_id}/injects/{pending['id']}/release",
        headers={"Authorization": f"Bearer {token}"},
    )).json()
    return released["id"]


async def _submit(client, token, exercise_id, inject_id, content="We isolated the systems."):
    return await client.post(
        f"/api/exercises/{exercise_id}/responses",
        json={"inject_id": inject_id, "content": content, "selected_option": "opt_a"},
        headers={"Authorization": f"Bearer {token}"},
    )


def _fake_provider(*texts: str, label: str = "test:model"):
    """A stand-in LLMProvider whose ``complete`` returns the given text(s).

    One text → every call returns it; multiple → consumed in order (side_effect),
    for the assess-then-suggest sequence in the pipeline test.
    """
    provider = MagicMock()
    provider.llm_model_label = label
    if len(texts) == 1:
        provider.complete = AsyncMock(return_value=texts[0])
    else:
        provider.complete = AsyncMock(side_effect=list(texts))
    return provider


def _assessment_json():
    return json.dumps({
        "assessment_text": "Good decision — isolating quickly limits blast radius.",
        "decision_quality": "good",
        "recommended_branch_option_id": "opt_a",
    })


def _suggestion_json():
    return json.dumps({
        "title": "Ransomware Note Found",
        "content": "A ransom demand has appeared on affected systems. Respond.",
        "target_teams": ["it_ops"],
    })


# ── llm_service unit tests ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_assess_response_stores_assessment(
    session: AsyncSession, facilitator: User, sample_scenario, active_exercise: Exercise
):
    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.models.scenario import Scenario
    from app.services.llm_service import _assess_response_result
    from app.services.scenario_service import export_definition

    inject = Inject(
        exercise_id=active_exercise.id,
        scenario_node_id="inject_01",
        title="Test",
        content="What do you do?",
        sequence_order=1,
        state=InjectState.released,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)

    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="We isolated immediately.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)

    scenario = (await session.get(Scenario, active_exercise.scenario_id))
    definition = export_definition(scenario)

    provider = _fake_provider(_assessment_json())
    with patch("app.services.llm_service.active_provider", return_value=provider):
        assessment, created = await _assess_response_result(
            session, response, inject, definition
        )
        replayed, replay_created = await _assess_response_result(
            session, response, inject, definition
        )

    assert created is True
    assert replay_created is False
    assert replayed.id == assessment.id
    provider.complete.assert_awaited_once()
    assert assessment.id is not None
    assert assessment.response_id == response.id
    assert assessment.decision_quality == "good"
    assert assessment.assessment_text == "Good decision — isolating quickly limits blast radius."
    assert assessment.recommended_branch_option_id == "opt_a"

    await session.refresh(response)
    assert response.assessment_id == assessment.id


@pytest.mark.asyncio
async def test_suggest_inject_stores_suggestion(
    session: AsyncSession, facilitator: User, sample_scenario, active_exercise: Exercise
):
    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.models.scenario import Scenario
    from app.services.llm_service import _suggest_inject_result
    from app.services.scenario_service import export_definition

    inject = Inject(
        exercise_id=active_exercise.id,
        scenario_node_id="inject_01",
        title="Test",
        content="What do you do?",
        sequence_order=1,
        state=InjectState.released,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)

    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="We isolated immediately.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)

    scenario = (await session.get(Scenario, active_exercise.scenario_id))
    definition = export_definition(scenario)

    provider = _fake_provider(_suggestion_json())
    with patch("app.services.llm_service.active_provider", return_value=provider):
        suggested, created = await _suggest_inject_result(
            session, response, inject, active_exercise, definition
        )
        replayed, replay_created = await _suggest_inject_result(
            session, response, inject, active_exercise, definition
        )

    assert created is True
    assert replay_created is False
    assert replayed.id == suggested.id
    provider.complete.assert_awaited_once()
    _, context, prompt, _ = provider.complete.await_args.args
    catalog = context.split("Participant teams: ", 1)[1].splitlines()[0]
    assert json.loads(catalog) == [
        {"id": "it_ops", "label": "IT Ops"},
        {"id": "legal", "label": "Legal"},
    ]
    assert "case-sensitive id values" in prompt
    assert "never labels" in prompt
    assert suggested.id is not None
    assert suggested.exercise_id == active_exercise.id
    assert suggested.title == "Ransomware Note Found"
    assert suggested.target_teams == ["it_ops"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({"title": "Update", "target_teams": ["unknown"]}, "not in this scenario"),
        ({"title": "Update", "target_teams": ["IT Ops"]}, "not in this scenario"),
        ({"title": "Update", "target_teams": "it_ops"}, "target_teams"),
        ({"target_teams": ["unknown"]}, "not in this scenario"),
    ],
)
async def test_suggest_inject_rejects_unknown_provider_target_teams(
    session: AsyncSession, facilitator: User, sample_scenario, active_exercise: Exercise,
    payload, error,
):
    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.models.scenario import Scenario
    from app.services.llm_service import suggest_inject
    from app.services.scenario_service import export_definition

    inject = Inject(
        exercise_id=active_exercise.id,
        scenario_node_id="inject_01",
        title="Test",
        content="What do you do?",
        sequence_order=1,
        state=InjectState.released,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)
    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="We isolated immediately.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)
    scenario = await session.get(Scenario, active_exercise.scenario_id)
    definition = export_definition(scenario)

    with patch(
        "app.services.llm_service.active_provider",
        return_value=_fake_provider(json.dumps({"content": "Update", **payload})),
    ), pytest.raises(ValueError, match=error):
        await suggest_inject(session, response, inject, active_exercise, definition)


@pytest.mark.asyncio
async def test_assess_response_handles_invalid_json(
    session: AsyncSession, facilitator: User, sample_scenario, active_exercise: Exercise
):
    """When the LLM returns non-JSON, assessment_text is the raw text."""
    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.models.scenario import Scenario
    from app.services.llm_service import assess_response
    from app.services.scenario_service import export_definition

    inject = Inject(
        exercise_id=active_exercise.id,
        scenario_node_id="inject_01",
        title="Test",
        content="What do you do?",
        sequence_order=1,
        state=InjectState.released,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)

    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="Some free text.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)

    scenario = (await session.get(Scenario, active_exercise.scenario_id))
    definition = export_definition(scenario)

    with patch(
        "app.services.llm_service.active_provider",
        return_value=_fake_provider("Plain text, not JSON."),
    ):
        assessment = await assess_response(session, response, inject, definition)

    assert assessment.assessment_text == "Plain text, not JSON."
    assert assessment.decision_quality is None


# ── REST endpoint tests ───────────────────────────────────────────────────────

async def test_trigger_assess_endpoint(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    inject_id = await _first_released_inject_id(client, facilitator_token, active_exercise.id)
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    active_exercise.llm_enabled = True
    session.add(active_exercise)
    await session.commit()

    with patch("app.routers.responses.queue_llm_pipeline", return_value=True) as queue:
        r = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
    assert r.status_code == 202
    assert r.json() == {"detail": "Assessment queued"}
    # ANY is the session: the enqueue rides the caller's transaction now (#213).
    queue.assert_called_once_with(ANY, resp["id"], inject_id, active_exercise.id)


async def test_trigger_assess_rejects_exercise_ai_opt_out(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    inject_id = await _first_released_inject_id(client, facilitator_token, active_exercise.id)
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()

    with patch("app.routers.responses.queue_llm_pipeline") as queue:
        denied = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
    assert denied.status_code == 409
    assert denied.json() == {"detail": "AI assessment is disabled for this exercise"}
    queue.assert_not_called()


async def test_trigger_assess_is_idempotent_while_task_is_inflight(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    inject_id = await _first_released_inject_id(client, facilitator_token, active_exercise.id)
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    active_exercise.llm_enabled = True
    session.add(active_exercise)
    await session.commit()

    with patch("app.routers.responses.queue_llm_pipeline", side_effect=[True, False]) as queue:
        first = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        second = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
    assert first.status_code == second.status_code == 202
    assert first.json() == {"detail": "Assessment queued"}
    assert second.json() == {"detail": "Assessment already queued"}
    assert queue.call_count == 2


async def test_trigger_assess_participant_forbidden(
    client: AsyncClient, facilitator_token: str, participant_token: str, active_exercise: Exercise
):
    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()

    r = await client.post(
        f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assess",
        headers={"Authorization": f"Bearer {participant_token}"},
    )
    assert r.status_code == 403


async def test_get_assessment_not_found_when_none(
    client: AsyncClient, facilitator_token: str, participant_token: str, active_exercise: Exercise
):
    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()

    r = await client.get(
        f"/api/exercises/{active_exercise.id}/responses/{resp['id']}/assessment",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 404


async def test_get_assessment_returns_data(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):

    from app.models.assessment import ResponseAssessment
    from app.models.response import Response

    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp_data = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()

    # Manually create an assessment record
    response = (await session.get(Response, resp_data["id"]))
    assessment = ResponseAssessment(
        response_id=response.id,
        llm_model="claude-sonnet-4-6",
        assessment_text="Solid response.",
        decision_quality="good",
    )
    session.add(assessment)
    await session.commit()
    await session.refresh(assessment)
    response.assessment_id = assessment.id
    session.add(response)
    await session.commit()

    r = await client.get(
        f"/api/exercises/{active_exercise.id}/responses/{resp_data['id']}/assessment",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 200
    data = r.json()
    assert data["decision_quality"] == "good"
    assert data["assessment_text"] == "Solid response."

    active_exercise.llm_enabled = True
    session.add(active_exercise)
    await session.commit()
    with (
        patch("app.services.llm_service.active_provider", return_value=None),
        patch("app.routers.responses.queue_llm_pipeline") as queue,
    ):
        duplicate = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{resp_data['id']}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
    assert duplicate.status_code == 202
    assert duplicate.json() == {"detail": "Assessment already exists"}
    queue.assert_not_called()


async def _assert_follow_up(client, url, headers, expected):
    result = await client.get(f"{url}/follow-up", headers=headers)
    assert result.status_code == 200
    assert result.json() == {"status": expected}


async def test_follow_up_status_is_owner_only_and_tracks_live_jobs(
    client: AsyncClient,
    facilitator_token: str,
    second_facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    from app.models.assessment import ResponseAssessment
    from app.services.exercise_service import create_exercise

    exercise_id = active_exercise.id
    inject_id = await _first_released_inject_id(client, facilitator_token, exercise_id)
    response_id = (await _submit(client, participant_token, exercise_id, inject_id)).json()["id"]
    base = f"/api/exercises/{exercise_id}/responses"
    url = f"{base}/{response_id}"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    assert (await client.get(f"{url}/follow-up")).status_code == 401
    for token in (participant_token, second_facilitator_token):
        denied = await client.get(
            f"{url}/follow-up", headers={"Authorization": f"Bearer {token}"}
        )
        assert denied.status_code == 403
    assert (await client.get(f"{base}/0/follow-up", headers=headers)).status_code == 404

    other = await create_exercise(
        session,
        scenario_id=active_exercise.scenario_id,
        title="Other exercise",
        created_by=active_exercise.created_by,
    )
    wrong_exercise = f"/api/exercises/{other.id}/responses/{response_id}/follow-up"
    assert (await client.get(wrong_exercise, headers=headers)).status_code == 404

    provider = _fake_provider()
    with patch("app.services.llm_service.active_provider", return_value=provider):
        await _assert_follow_up(client, url, headers, "unavailable")
        active_exercise.llm_enabled = True
        await session.commit()
        await _assert_follow_up(client, url, headers, "not_applicable")
        session.add(ResponseAssessment(
            response_id=response_id, llm_model="test:model", assessment_text="Saved"
        ))
        await session.commit()
        with patch("app.services.llm_service.active_provider", return_value=None):
            await _assert_follow_up(client, url, headers, "unavailable")

        await _assert_follow_up(client, url, headers, "retryable")
        retry = await client.post(f"{url}/assess", headers=headers)
        assert retry.status_code == 202
        assert retry.json() == {"detail": "Assessment queued"}
        await _assert_follow_up(client, url, headers, "running")
        connection = await session.connection()
        for state, expected in (("doing", "running"), ("failed", "retryable")):
            changed = await connection.execute(
                text("UPDATE procrastinate_jobs SET status = :state WHERE queueing_lock = :key"),
                {"state": state, "key": f"assess:{response_id}"},
            )
            assert changed.rowcount == 1
            await _assert_follow_up(client, url, headers, expected)
    provider.complete.assert_not_awaited()


@pytest.mark.parametrize("free_text", [True, False])
async def test_manual_assessment_retries_only_missing_suggestion(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
    monkeypatch,
    free_text: bool,
):
    from app.models.assessment import ResponseAssessment
    from app.models.response import Response
    from app.models.suggested_inject import SuggestedInject
    from app.services import llm_service, scenario_service

    exercise_id = active_exercise.id
    inject_id = await _first_released_inject_id(client, facilitator_token, exercise_id)
    response_id = (await _submit(client, participant_token, exercise_id, inject_id)).json()["id"]
    active_exercise.llm_enabled = True
    await session.commit()
    if not free_text:
        definition = await scenario_service.definition_for_exercise(session, exercise_id)
        definition.injects[0].free_text_response = False
        monkeypatch.setattr(
            scenario_service, "definition_for_exercise", AsyncMock(return_value=definition)
        )

    path = f"/api/exercises/{exercise_id}"
    response_url = f"{path}/responses/{response_id}"
    url = f"{response_url}/assess"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    args = (response_id, inject_id, exercise_id)
    provider = _fake_provider(_assessment_json(), TimeoutError(), _suggestion_json())
    monkeypatch.setattr(llm_service, "active_provider", lambda: provider)
    connection = await session.connection()
    monkeypatch.setattr(
        llm_service,
        "AsyncSession",
        lambda *args, **kwargs: AsyncSession(
            connection, expire_on_commit=False, join_transaction_mode="create_savepoint"
        ),
    )
    assessments = select(ResponseAssessment).where(ResponseAssessment.response_id == response_id)
    suggestions = select(SuggestedInject).where(
        SuggestedInject.triggered_by_response_id == response_id
    )
    with patch("app.routers.responses.queue_llm_pipeline", return_value=True) as queue:
        if free_text:
            with pytest.raises(TimeoutError):
                await llm_service._run_llm_pipeline(*args)
        else:
            await llm_service._run_llm_pipeline(*args)

        assessment = (await session.exec(assessments)).one()
        response = await session.get(Response, response_id)
        assert response.assessment_id == assessment.id
        # A legacy row may have the assessment without its reverse pointer.
        response.assessment_id = None
        await session.commit()
        await _assert_follow_up(
            client, response_url, headers, "retryable" if free_text else "not_applicable"
        )
        # Reading status must not repair a legacy reverse pointer or start a retry.
        assert response.assessment_id is None
        queue.assert_not_awaited()
        if free_text:
            retry = await client.post(url, headers=headers)
            assert retry.status_code == 202
            assert retry.json() == {"detail": "Assessment queued"}
            queue.assert_awaited_once_with(ANY, *args)
            queue.reset_mock()
            await llm_service._run_llm_pipeline(*args)
            suggestion = (await session.exec(suggestions)).one()
            assert suggestion.target_teams == ["it_ops"]
            await _assert_follow_up(client, response_url, headers, "complete")
            rejected = await client.post(
                f"{path}/suggested-injects/{suggestion.id}/reject", headers=headers
            )
            assert rejected.json()["status"] == "rejected"
            await _assert_follow_up(client, response_url, headers, "complete")

        done = await client.post(url, headers=headers)
        assert done.status_code == 202
        assert done.json() == {"detail": "Assessment already exists"}
        queue.assert_not_awaited()
        assert response.assessment_id == assessment.id
        await llm_service._run_llm_pipeline(*args)
    assert provider.complete.await_count == (3 if free_text else 1)
    assert (await session.exec(assessments)).one().id == assessment.id
    saved = (await session.exec(suggestions)).all()
    assert [s.status for s in saved] == (["rejected"] if free_text else [])


# ── Suggested injects CRUD ────────────────────────────────────────────────────

async def _make_suggested(
    session: AsyncSession, exercise_id: int, response_id: int, title="Follow-up"
):
    from app.models.suggested_inject import SuggestedInject

    s = SuggestedInject(
        exercise_id=exercise_id,
        triggered_by_response_id=response_id,
        title=title,
        content="What is your next action?",
        llm_model="claude-sonnet-4-6",
    )
    session.add(s)
    await session.commit()
    await session.refresh(s)
    return s


async def test_list_suggested_injects(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    from app.models.response import Response

    second_response = Response(
        inject_id=inject_id,
        exercise_id=active_exercise.id,
        user_id=active_exercise.created_by,
        content="Facilitator replay fixture",
    )
    session.add(second_response)
    await session.commit()
    await session.refresh(second_response)
    assert second_response.id is not None
    (await _make_suggested(session, active_exercise.id, resp["id"], "First suggestion"))
    (await _make_suggested(
        session,
        active_exercise.id,
        second_response.id,
        "Second suggestion",
    ))

    r = await client.get(
        f"/api/exercises/{active_exercise.id}/suggested-injects",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 200
    titles = [s["title"] for s in r.json()]
    assert "First suggestion" in titles
    assert "Second suggestion" in titles


async def test_list_suggested_participant_forbidden(
    client: AsyncClient, participant_token: str, active_exercise: Exercise
):
    r = await client.get(
        f"/api/exercises/{active_exercise.id}/suggested-injects",
        headers={"Authorization": f"Bearer {participant_token}"},
    )
    assert r.status_code == 403


async def test_approve_suggested_inject(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    suggested = (await _make_suggested(session, active_exercise.id, resp["id"]))

    r = await client.post(
        f"/api/exercises/{active_exercise.id}/suggested-injects/{suggested.id}/approve",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 201
    data = r.json()
    assert data["title"] == "Follow-up"
    assert data["state"] == "pending"

    # Suggestion status updated
    from app.models.suggested_inject import SuggestedInjectStatus
    await session.refresh(suggested)
    assert suggested.status == SuggestedInjectStatus.approved


async def test_approve_already_approved_returns_409(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    from app.models.suggested_inject import SuggestedInjectStatus

    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    suggested = (await _make_suggested(session, active_exercise.id, resp["id"]))
    suggested.status = SuggestedInjectStatus.approved
    session.add(suggested)
    await session.commit()

    r = await client.post(
        f"/api/exercises/{active_exercise.id}/suggested-injects/{suggested.id}/approve",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 409


async def test_reject_suggested_inject(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    inject_id = (await _first_released_inject_id(client, facilitator_token, active_exercise.id))
    resp = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    suggested = (await _make_suggested(session, active_exercise.id, resp["id"]))

    r = await client.post(
        f"/api/exercises/{active_exercise.id}/suggested-injects/{suggested.id}/reject",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "rejected"


async def test_other_facilitator_denied_assessment_and_suggestion_routes(
    client: AsyncClient,
    facilitator_token: str,
    second_facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    from app.models.suggested_inject import SuggestedInjectStatus

    inject_id = await _first_released_inject_id(client, facilitator_token, active_exercise.id)
    response = (await _submit(client, participant_token, active_exercise.id, inject_id)).json()
    suggested = await _make_suggested(
        session, active_exercise.id, response["id"], "Protected suggestion"
    )
    active_exercise.llm_enabled = True
    session.add(active_exercise)
    await session.commit()
    attacker_headers = {"Authorization": f"Bearer {second_facilitator_token}"}

    with patch("app.routers.responses.queue_llm_pipeline") as queue:
        assess = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{response['id']}/assess",
            headers=attacker_headers,
        )
    assessment = await client.get(
        f"/api/exercises/{active_exercise.id}/responses/{response['id']}/assessment",
        headers=attacker_headers,
    )
    listed = await client.get(
        f"/api/exercises/{active_exercise.id}/suggested-injects",
        headers=attacker_headers,
    )
    approved = await client.post(
        f"/api/exercises/{active_exercise.id}/suggested-injects/{suggested.id}/approve",
        headers=attacker_headers,
    )
    rejected = await client.post(
        f"/api/exercises/{active_exercise.id}/suggested-injects/{suggested.id}/reject",
        headers=attacker_headers,
    )

    assert {assess.status_code, assessment.status_code, listed.status_code} == {403}
    assert approved.status_code == rejected.status_code == 403
    queue.assert_not_called()
    await session.refresh(suggested)
    assert suggested.status == SuggestedInjectStatus.pending_review


async def test_queue_llm_pipeline_deduplicates_across_replicas(session: AsyncSession):
    """One assessment per response, arbitrated by the database rather than by one
    process's memory (#213).

    The old in-process set could not see a manual re-trigger served by another replica,
    so each would have bought its own provider call. A queueing lock is a partial unique
    index over jobs still to do, so the second enqueue simply loses.
    """
    from app.services import llm_service

    assert await llm_service.queue_llm_pipeline(session, 101, 202, 303) is True
    assert await llm_service.queue_llm_pipeline(session, 101, 202, 303) is False

    connection = await session.connection()
    count = (
        await connection.execute(
            text(
                "SELECT count(*) FROM procrastinate_jobs "
                "WHERE task_name = :task AND queueing_lock = 'assess:101'"
            ),
            {"task": task_queue.TASK_ASSESS_RESPONSE},
        )
    ).scalar_one()
    assert count == 1


async def test_a_losing_enqueue_does_not_poison_the_callers_transaction(
    session: AsyncSession,
):
    """The savepoint in defer_job_once earning its keep: a raw unique violation would
    abort everything the request had done before it."""
    from app.services import llm_service

    await llm_service.queue_llm_pipeline(session, 111, 222, 333)
    await llm_service.queue_llm_pipeline(session, 111, 222, 333)

    # The session is still usable, which it would not be after an unhandled IntegrityError.
    assert (await session.exec(select(Exercise).limit(1))) is not None


@pytest.mark.asyncio
async def test_run_llm_pipeline_broadcasts_to_facilitator(
    session: AsyncSession, facilitator: User, sample_scenario, active_exercise: Exercise
):
    """run_llm_pipeline calls send_to_facilitators with assessment_ready and inject_suggested."""
    from unittest.mock import patch as _patch

    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.services.llm_service import run_llm_pipeline

    active_exercise.llm_enabled = True
    session.add(active_exercise)
    await session.commit()

    inject = Inject(
        exercise_id=active_exercise.id,
        scenario_node_id="inject_01",
        title="Test",
        content="What do you do?",
        sequence_order=1,
        state=InjectState.released,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)

    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="We isolated the affected hosts.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)

    broadcast_calls = []

    async def _fake_send(exercise_id, message):
        broadcast_calls.append(message)

    # Track the worker session itself. The fixture's outer transaction stays open.
    worker = AsyncSession(
        await session.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    transactions = []
    replies = iter([_assessment_json(), _suggestion_json()])

    async def complete(*args, **kwargs):
        transactions.append(worker.in_transaction())
        return next(replies)

    provider = _fake_provider()
    provider.complete.side_effect = complete
    with (
        _patch("app.services.llm_service.active_provider", return_value=provider),
        _patch("app.services.llm_service.AsyncSession", return_value=worker),
        # Patch the projector's `manager`, not ws_manager's module attribute (#212).
        # llm_service used to import `manager` lazily *inside* the function, so patching
        # the module attribute was re-resolved at call time. The frames now terminate in
        # ws_projector, which binds `manager` at import — so that is the reference the
        # patch has to replace, or the mock is simply never consulted.
        _patch("app.services.ws_projector.manager") as mock_manager,
    ):
        mock_manager.send_to_facilitators = AsyncMock(side_effect=_fake_send)
        await run_llm_pipeline(response.id, inject.id, active_exercise.id)

    assert transactions == [False, False]
    types = [c["type"] for c in broadcast_calls]
    assert "assessment_ready" in types
    assert "inject_suggested" in types


@pytest.mark.asyncio
async def test_run_llm_pipeline_respects_exercise_ai_opt_out(
    session: AsyncSession, facilitator: User, active_exercise: Exercise
):
    from unittest.mock import patch as _patch

    from app.models.inject import Inject
    from app.models.response import Response
    from app.services.llm_service import run_llm_pipeline

    inject = (
        await session.exec(select(Inject).where(Inject.exercise_id == active_exercise.id))
    ).first()
    response = Response(
        inject_id=inject.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="This must not leave the deployment.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)
    provider = _fake_provider(_assessment_json())
    test_engine = await session.connection()

    with (
        _patch("app.services.llm_service.active_provider", return_value=provider),
        _patch("app.services.llm_service.engine", test_engine),
        _patch("app.services.ws_manager.manager") as manager,
    ):
        await run_llm_pipeline(response.id, inject.id, active_exercise.id)

    provider.complete.assert_not_awaited()
    manager.send_to_facilitators.assert_not_called()


@pytest.mark.asyncio
async def test_run_llm_pipeline_rejects_mismatched_response_inject_relationship(
    session: AsyncSession, facilitator: User, active_exercise: Exercise
):
    from unittest.mock import patch as _patch

    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.services.llm_service import run_llm_pipeline

    active_exercise.llm_enabled = True
    session.add(active_exercise)
    first = Inject(
        exercise_id=active_exercise.id,
        title="First",
        content="First",
        sequence_order=90,
        state=InjectState.released,
    )
    second = Inject(
        exercise_id=active_exercise.id,
        title="Second",
        content="Second",
        sequence_order=91,
        state=InjectState.released,
    )
    session.add(first)
    session.add(second)
    await session.commit()
    await session.refresh(first)
    await session.refresh(second)
    response = Response(
        inject_id=first.id,
        exercise_id=active_exercise.id,
        user_id=facilitator.id,
        content="Bound to the first inject.",
    )
    session.add(response)
    await session.commit()
    await session.refresh(response)
    provider = _fake_provider(_assessment_json())
    test_engine = await session.connection()

    with (
        _patch("app.services.llm_service.active_provider", return_value=provider),
        _patch("app.services.llm_service.engine", test_engine),
        _patch("app.services.ws_manager.manager") as manager,
    ):
        await run_llm_pipeline(response.id, second.id, active_exercise.id)

    provider.complete.assert_not_awaited()
    manager.send_to_facilitators.assert_not_called()


async def test_failed_assessment_enqueue_rolls_back_response_and_job(
    session: AsyncSession, client: AsyncClient, facilitator_token: str,
    participant: User, active_exercise: Exercise, monkeypatch,
):
    from app.models.inject import Inject, InjectState
    from app.models.response import Response
    from app.services import llm_service
    from app.services.response_service import submit_response

    exercise_id = active_exercise.id
    active_exercise.llm_enabled = True
    await session.commit()
    inject_id = await _first_released_inject_id(client, facilitator_token, exercise_id)
    enqueue = llm_service.queue_llm_pipeline
    jobs = text(
        "SELECT count(*) FROM procrastinate_jobs "
        "WHERE task_name = :task AND args->>'exercise_id' = :exercise"
    )
    params = {"task": task_queue.TASK_ASSESS_RESPONSE, "exercise": str(exercise_id)}

    async def fail_after_enqueue(session, *args):
        assert await enqueue(session, *args)
        assert (await (await session.connection()).execute(jobs, params)).scalar_one() == 1
        raise RuntimeError("assessment queue failed")

    monkeypatch.setattr(llm_service, "queue_llm_pipeline", fail_after_enqueue)
    with pytest.raises(RuntimeError, match="assessment queue failed"):
        await submit_response(
            session, exercise_id=exercise_id, inject_id=inject_id,
            user_id=participant.id, group_id="it_ops", content="Review", selected_option="opt_a",
        )
    assert (await (await session.connection()).execute(jobs, params)).scalar_one() == 0
    assert (await session.exec(select(Response).where(Response.inject_id == inject_id))).all() == []
    assert (await session.get(Inject, inject_id)).state == InjectState.released


@pytest.mark.parametrize("enabled", [True, False])
async def test_automatic_assessment_respects_exercise_setting(
    session: AsyncSession, client: AsyncClient, facilitator_token: str,
    participant_token: str, active_exercise: Exercise, enabled: bool,
):
    active_exercise.llm_enabled = enabled
    await session.commit()
    inject_id = await _first_released_inject_id(client, facilitator_token, active_exercise.id)
    result = await _submit(client, participant_token, active_exercise.id, inject_id)
    assert result.status_code == 201
    response_id = result.json()["id"]
    connection = await session.connection()
    count = await connection.execute(
        text("SELECT count(*) FROM procrastinate_jobs WHERE queueing_lock=:key"),
        {"key": f"assess:{response_id}"},
    )
    assert count.scalar_one() == int(enabled)
    if enabled:
        retry = await client.post(
            f"/api/exercises/{active_exercise.id}/responses/{response_id}/assess",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        assert retry.json() == {"detail": "Assessment already queued"}
