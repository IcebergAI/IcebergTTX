"""PostgreSQL concurrency and rollback coverage for #125."""

import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.communication import Communication
from app.models.exercise import Exercise, ExerciseState
from app.models.inject import Inject, InjectState
from app.models.response import Response
from app.models.scenario import Scenario
from app.models.suggested_inject import SuggestedInject, SuggestedInjectStatus
from app.models.user import User, UserRole
from app.routers.suggested_injects import approve as approve_suggested_inject
from app.schemas.scenario_json import InjectNode, ParticipantTeam, ScenarioDefinition, TriggerComm
from app.services.exercise_service import create_exercise, enrol_member, transition_state
from app.services.inject_service import release_inject
from app.services.response_service import submit_response
from app.services.scenario_service import create_scenario


async def _persisted_active_exercise(
    *, reviewer: User | None = None, trigger: TriggerComm | None = None
) -> tuple[int, int, int, int, int]:
    """Create data committed outside the per-test rollback transaction."""
    unique = uuid4().hex
    async with AsyncSession(engine, expire_on_commit=False) as setup:
        facilitator = User(
            email=f"transaction-{unique}@example.test",
            display_name="Transaction Facilitator",
            role=UserRole.facilitator,
        )
        participant = User(
            email=f"participant-{unique}@example.test",
            display_name="Transaction Participant",
            role=UserRole.participant,
        )
        setup.add_all([facilitator, participant])
        start = InjectNode(id="start", title="Start", content="Respond")
        if trigger is not None:
            start.triggers_communications = [trigger]
        nodes = [start]
        teams = []
        if reviewer is not None:
            setup.add(reviewer)
            teams.append(ParticipantTeam(id="review", label="Review"))
            start.next_inject_id = "followup"
            nodes.append(InjectNode(
                id="followup", title="Follow up", content="Check", release_at_minutes=0,
            ))
        await setup.commit()
        scenario = await create_scenario(
            setup,
            definition=ScenarioDefinition(
                title=f"Transaction scenario {unique}",
                participant_teams=teams,
                injects=nodes,
                start_inject_id="start",
            ),
            created_by=facilitator.id,
        )
        exercise = await create_exercise(
            setup,
            scenario_id=scenario.id,
            title=f"Transaction exercise {unique}",
            created_by=facilitator.id,
        )
        await enrol_member(setup, exercise=exercise, user_id=participant.id)
        if reviewer is not None:
            await enrol_member(setup, exercise=exercise, user_id=reviewer.id, group_id="review")
        exercise = await transition_state(
            setup, exercise, ExerciseState.active, actor_id=facilitator.id
        )
        inject = (
            await setup.exec(select(Inject).where(
                Inject.exercise_id == exercise.id, Inject.scenario_node_id == "start"
            ))
        ).one()
        return facilitator.id, participant.id, scenario.id, exercise.id, inject.id


async def _cleanup(
    exercise_id: int,
    scenario_id: int,
    facilitator_id: int,
    participant_id: int,
    *other_users: int,
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as cleanup:
        exercise = await cleanup.get(Exercise, exercise_id)
        if exercise is not None:
            await cleanup.delete(exercise)
            await cleanup.commit()
        scenario = await cleanup.get(Scenario, scenario_id)
        if scenario is not None:
            await cleanup.delete(scenario)
            await cleanup.commit()

        for user_id in (facilitator_id, participant_id, *other_users):
            user = await cleanup.get(User, user_id)
            if user is not None:
                await cleanup.delete(user)
        await cleanup.commit()


async def test_stale_inject_release_emits_one_committed_state_change(monkeypatch):
    """Simultaneous releases commit and emit side effects exactly once."""
    facilitator_id, participant_id, scenario_id, exercise_id, inject_id = (
        await _persisted_active_exercise()
    )

    # Both side effects of a release are now subscribers to InjectReleased (#212), so patch
    # the registry rather than the two private functions that used to be called inline.
    # Patching the module attributes would NOT intercept: the registry captured the
    # original function objects when ws_projector was imported.
    from app.services import domain_events, ws_projector  # noqa: F401  (registers subscribers)

    broadcast = AsyncMock()
    trigger = AsyncMock()
    monkeypatch.setitem(
        domain_events._subscribers, domain_events.InjectReleased, [broadcast, trigger]
    )
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as winner_session,
            AsyncSession(engine, expire_on_commit=False) as loser_session,
        ):
            winner_view = await winner_session.get(Inject, inject_id)
            loser_view = await loser_session.get(Inject, inject_id)
            assert winner_view is not None and loser_view is not None
            outcomes = await asyncio.gather(
                release_inject(winner_session, winner_view, facilitator_id),
                release_inject(loser_session, loser_view, facilitator_id),
                return_exceptions=True,
            )
            winners = [outcome for outcome in outcomes if isinstance(outcome, Inject)]
            conflicts = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
            assert len(winners) == 1 and winners[0].state == InjectState.released
            assert len(conflicts) == 1 and conflicts[0].status_code == 409
            broadcast.assert_awaited_once()
            trigger.assert_awaited_once()
        async with AsyncSession(engine, expire_on_commit=False) as verify:
            stored = await verify.get(Inject, inject_id)
            assert stored is not None and stored.state == InjectState.released
    finally:
        await _cleanup(exercise_id, scenario_id, facilitator_id, participant_id)


async def test_concurrent_suggestion_approval_creates_one_inject():
    """The suggestion row lock serializes replays into one durable approval."""
    facilitator_id, participant_id, scenario_id, exercise_id, inject_id = (
        await _persisted_active_exercise()
    )
    try:
        async with AsyncSession(engine, expire_on_commit=False) as setup:
            response = Response(
                inject_id=inject_id,
                exercise_id=exercise_id,
                user_id=participant_id,
                content="Contain the incident",
            )
            setup.add(response)
            await setup.flush()
            assert response.id is not None
            suggestion = SuggestedInject(
                exercise_id=exercise_id,
                triggered_by_response_id=response.id,
                title="Follow-up",
                content="Validate containment",
                llm_model="test-provider",
            )
            setup.add(suggestion)
            await setup.commit()
            suggestion_id = suggestion.id
            assert suggestion_id is not None

        async def approve_once():
            async with AsyncSession(engine, expire_on_commit=False) as concurrent_session:
                facilitator = await concurrent_session.get(User, facilitator_id)
                assert facilitator is not None
                return await approve_suggested_inject(
                    exercise_id,
                    suggestion_id,
                    facilitator,
                    concurrent_session,
                )

        outcomes = await asyncio.gather(approve_once(), approve_once(), return_exceptions=True)
        assert sum(isinstance(outcome, dict) for outcome in outcomes) == 1
        conflicts = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
        assert len(conflicts) == 1 and conflicts[0].status_code == 409

        async with AsyncSession(engine, expire_on_commit=False) as verify:
            suggestion = await verify.get(SuggestedInject, suggestion_id)
            assert suggestion is not None
            assert suggestion.status == SuggestedInjectStatus.approved
            injects = (
                await verify.exec(select(Inject).where(Inject.exercise_id == exercise_id))
            ).all()
            assert len(injects) == 2
    finally:
        await _cleanup(exercise_id, scenario_id, facilitator_id, participant_id)


async def test_concurrent_response_submissions_keep_one_response():
    """The unique identity constraint converts a duplicate write into HTTP 409."""
    facilitator_id, participant_id, scenario_id, exercise_id, inject_id = (
        await _persisted_active_exercise()
    )
    try:
        async with AsyncSession(engine, expire_on_commit=False) as release_session:
            inject = await release_session.get(Inject, inject_id)
            assert inject is not None
            await release_inject(release_session, inject, facilitator_id)

        async def submit_once():
            async with AsyncSession(engine, expire_on_commit=False) as concurrent_session:
                return await submit_response(
                    concurrent_session,
                    inject_id=inject_id,
                    exercise_id=exercise_id,
                    user_id=participant_id,
                    content="Contain the incident",
                )

        outcomes = await asyncio.gather(submit_once(), submit_once(), return_exceptions=True)
        assert sum(not isinstance(outcome, Exception) for outcome in outcomes) == 1
        conflicts = [outcome for outcome in outcomes if isinstance(outcome, HTTPException)]
        assert len(conflicts) == 1 and conflicts[0].status_code == 409
        async with AsyncSession(engine, expire_on_commit=False) as verify:
            responses = (
                await verify.exec(select(Response).where(Response.inject_id == inject_id))
            ).all()
            assert len(responses) == 1
    finally:
        await _cleanup(exercise_id, scenario_id, facilitator_id, participant_id)


@pytest.mark.parametrize("state", [ExerciseState.paused, ExerciseState.completed])
async def test_stale_response_cannot_change_an_inactive_exercise(state):
    """A pause or completion can commit after the route's initial read (#368)."""
    facilitator, participant, scenario, exercise_id, inject_id = await _persisted_active_exercise()
    try:
        async with (
            AsyncSession(engine, expire_on_commit=False) as owner,
            AsyncSession(engine, expire_on_commit=False) as stale,
        ):
            await release_inject(owner, await owner.get(Inject, inject_id), facilitator)
            original = await stale.get(Exercise, exercise_id)
            assert original.state == ExerciseState.active
            await transition_state(owner, await owner.get(Exercise, exercise_id), state)
            with pytest.raises(HTTPException) as conflict:
                await submit_response(
                    stale, exercise_id=exercise_id, inject_id=inject_id,
                    user_id=participant, content="Late arrival",
                )
            assert conflict.value.status_code == 409
        async with AsyncSession(engine) as check:
            responses = await check.exec(select(Response).where(Response.inject_id == inject_id))
            assert responses.first() is None
            assert (await check.get(Inject, inject_id)).state == InjectState.released
    finally:
        await _cleanup(exercise_id, scenario, facilitator, participant)


async def test_triggered_comm_claimed_during_resume_is_delivered(monkeypatch):
    """Resume skips a waiting job that a worker claims before the resume commits."""
    from app.services import schedule_service, task_queue

    trigger = TriggerComm(
        external_entity="Support", direction="inbound", subject="Update", body="Ready"
    )
    facilitator, participant, scenario, exercise_id, inject_id = await _persisted_active_exercise(
        trigger=trigger
    )
    schedule = schedule_service.schedule_exercise_communications
    job_filter = "task_name = :task AND args->>'exercise_id' = :exercise"
    params = {"task": task_queue.TASK_DELIVER_COMM, "exercise": str(exercise_id)}

    async def claim_after_scan(session, exercise):
        await schedule(session, exercise)
        conn = await session.connection()
        jobs = await conn.execute(
            text(f"SELECT status FROM procrastinate_jobs WHERE {job_filter}"), params
        )
        assert jobs.scalar_one() == "todo"
        worker = tasks.create_task(
            task_queue.deliver_triggered_comm(
                exercise_id=exercise_id, inject_id=inject_id, node_id="start", trigger_index=0
            )
        )
        # Commit only once PostgreSQL sees the worker waiting on this transaction.
        # An unlocked worker instead finishes against the old paused state.
        blocked = text(
            "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
        )
        while not worker.done() and not (await conn.execute(blocked)).scalar_one():
            await asyncio.sleep(0.01)

    try:
        async with AsyncSession(engine, expire_on_commit=False) as owner:
            await release_inject(owner, await owner.get(Inject, inject_id), facilitator)
            exercise = await transition_state(
                owner, await owner.get(Exercise, exercise_id), ExerciseState.paused
            )
            monkeypatch.setattr(
                schedule_service, "schedule_exercise_communications", claim_after_scan
            )
            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                await transition_state(owner, exercise, ExerciseState.active)
            delivered = await owner.exec(
                select(Communication).where(Communication.exercise_id == exercise_id)
            )
            assert delivered.one().trigger_key == "start:0"
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM procrastinate_jobs WHERE {job_filter}"), params)
        await _cleanup(exercise_id, scenario, facilitator, participant)


async def test_two_teams_submit_together_and_release_once(monkeypatch):
    """Both responses can hold FK locks before the first resolution starts (#360)."""
    from app.services import audit_service, response_service, task_queue

    reviewer = User(
        email=f"review-{uuid4().hex}@example.test", display_name="Reviewer",
        role=UserRole.participant,
    )
    facilitator_id, participant_id, scenario_id, exercise_id, inject_id = (
        await _persisted_active_exercise(reviewer=reviewer)
    )
    barrier = asyncio.Barrier(2)
    compute = response_service.compute_next_inject_ids

    async def after_flush(*args, **kwargs):
        await asyncio.wait_for(barrier.wait(), 10)
        return await compute(*args, **kwargs)

    async def submit(user_id, group):
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await submit_response(
                session, exercise_id=exercise_id, inject_id=inject_id,
                user_id=user_id, group_id=group, content="Reviewed",
            )

    job_filter = "task_name = :task AND args->>'exercise_id' = :exercise"
    params = {"task": task_queue.TASK_RELEASE_INJECT, "exercise": str(exercise_id)}
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            await release_inject(session, await session.get(Inject, inject_id), facilitator_id)
        monkeypatch.setattr(response_service, "compute_next_inject_ids", after_flush)
        results = await asyncio.gather(
            submit(participant_id, None), submit(reviewer.id, "review"), return_exceptions=True
        )
        assert results == [None, None]
        async with AsyncSession(engine) as check:
            assert (await check.get(Inject, inject_id)).state == InjectState.resolved
            jobs = await (await check.connection()).execute(
                text(f"SELECT args->>'inject_id' FROM procrastinate_jobs WHERE {job_filter}"),
                params,
            )
            followup_id = int(jobs.scalar_one())

        audit = Mock()
        monkeypatch.setattr(audit_service, "emit", audit)
        await asyncio.gather(*(
            task_queue.release_scheduled_inject(exercise_id=exercise_id, inject_id=followup_id)
            for _ in range(2)
        ))
        audit.assert_called_once()
        assert audit.call_args.args[0] == "inject.release"
        async with AsyncSession(engine) as check:
            assert (await check.get(Inject, followup_id)).state == InjectState.released
    finally:
        async with engine.begin() as conn:
            await conn.execute(text(f"DELETE FROM procrastinate_jobs WHERE {job_filter}"), params)
        await _cleanup(exercise_id, scenario_id, facilitator_id, participant_id, reviewer.id)


async def test_exercise_seeding_failure_rolls_back_parent_and_children(monkeypatch):
    """The exercise does not survive when scenario seeding fails before commit."""
    unique = uuid4().hex
    facilitator_id = scenario_id = None
    try:
        async with AsyncSession(engine, expire_on_commit=False) as setup:
            facilitator = User(
                email=f"rollback-{unique}@example.test",
                display_name="Rollback Facilitator",
                role=UserRole.facilitator,
            )
            setup.add(facilitator)
            await setup.commit()
            facilitator_id = facilitator.id
            scenario = await create_scenario(
                setup,
                definition=ScenarioDefinition(
                    title=f"Rollback scenario {unique}",
                    injects=[InjectNode(id="start", title="Start", content="Respond")],
                    start_inject_id="start",
                ),
                created_by=facilitator.id,
            )
            scenario_id = scenario.id

            async def fail_seed(*_args, **_kwargs):
                raise RuntimeError("simulated seed failure")

            monkeypatch.setattr(
                "app.services.exercise_service.seed_injects_from_scenario", fail_seed
            )
            with pytest.raises(RuntimeError, match="simulated seed failure"):
                await create_exercise(
                    setup,
                    scenario_id=scenario.id,
                    title="Must roll back",
                    created_by=facilitator.id,
                )

        async with AsyncSession(engine, expire_on_commit=False) as verify:
            exercises = (
                await verify.exec(select(Exercise).where(Exercise.scenario_id == scenario_id))
            ).all()
            assert exercises == []
    finally:
        async with AsyncSession(engine, expire_on_commit=False) as cleanup:
            if scenario_id is not None:
                scenario = await cleanup.get(Scenario, scenario_id)
                if scenario is not None:
                    await cleanup.delete(scenario)
            if facilitator_id is not None:
                facilitator = await cleanup.get(User, facilitator_id)
                if facilitator is not None:
                    await cleanup.delete(facilitator)
            await cleanup.commit()
