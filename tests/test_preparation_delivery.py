"""Private preparation receipts and replay of durable reminder jobs."""

import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import partial
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlmodel import select

from app.models.exercise import ExerciseState
from app.models.preparation import ExercisePlan, PreparationNotice
from app.models.user import UserRole
from app.services import exercise_service, notice_service, task_queue

NOW = datetime(2031, 1, 1, tzinfo=UTC)


@pytest.fixture
async def due_plan(session, draft_exercise, monkeypatch):
    monkeypatch.setattr(task_queue, "now", lambda: NOW)
    plan = ExercisePlan(
        exercise_id=draft_exercise.id,
        updated_by=draft_exercise.created_by,
        revision=2,
        starts_at=NOW + timedelta(minutes=15),
        reminder_minutes=15,
    )
    session.add(plan)
    await session.commit()
    return plan


async def _notices(session, exercise_id):
    statement = select(PreparationNotice).where(PreparationNotice.exercise_id == exercise_id)
    return (await session.exec(statement)).all()


async def test_plan_queues_only_ids_once_and_cancellation_adds_no_job(
    client, session, draft_exercise, facilitator_token, monkeypatch
):
    queued = AsyncMock(return_value=True)
    monkeypatch.setattr(task_queue, "defer_job_once", queued)
    eid = draft_exercise.id
    url = f"/api/exercises/{eid}/preparation/plan"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    body = {
        "local_start": "2035-05-06T12:00",
        "timezone": "UTC",
        "fold": None,
        "duration_minutes": 60,
        "required_checks": [],
    }
    for revision, minutes, expected in [(0, 15, 1), (1, 15, 1), (1, None, 2)]:
        body.update(revision=revision, reminder_minutes=minutes)
        response = await client.put(url, json=body, headers=headers)
        assert response.status_code == 200
        assert response.json() == {"revision": expected}
    queued.assert_awaited_once_with(
        session,
        task_queue.TASK_PREPARATION_REMINDER,
        args={"exercise_id": eid, "revision": 1},
        scheduled_at=datetime(2035, 5, 6, 11, 45, tzinfo=UTC),
        queueing_lock=f"preparation:{eid}:1",
    )
    assert await _notices(session, eid) == []


async def test_worker_replay_commits_one_creator_receipt(
    session, draft_exercise, due_plan, second_facilitator, monkeypatch
):
    await exercise_service.enrol_member(
        session, exercise=draft_exercise, user_id=second_facilitator.id
    )
    monkeypatch.setattr(task_queue, "AsyncSession", lambda *a, **kw: nullcontext(session))
    eid, owner = draft_exercise.id, draft_exercise.created_by
    for _ in range(2):
        await task_queue.preparation_reminder(exercise_id=eid, revision=2)
        await session.rollback()  # Only a committed receipt should survive.
        (receipt,) = await _notices(session, eid)
        assert (receipt.recipient_id, receipt.revision) == (owner, 2)
        assert (receipt.kind, receipt.outcome) == ("reminder", "delivered")
    await session.refresh(draft_exercise)
    assert draft_exercise.state == ExerciseState.draft


@pytest.mark.parametrize("reason", ["inactive", "demoted", "demoted_admin"])
async def test_unavailable_creator_outcome_survives_replay(session, due_plan, facilitator, reason):
    if reason == "inactive":
        facilitator.is_active = False
    else:
        facilitator.role = UserRole.participant
        facilitator.is_admin = reason == "demoted_admin"
    await session.flush()
    await notice_service.deliver(session, due_plan.exercise_id, 2)
    facilitator.is_active = True
    facilitator.role = UserRole.facilitator
    await session.flush()
    await notice_service.deliver(session, due_plan.exercise_id, 2)
    (receipt,) = await _notices(session, due_plan.exercise_id)
    assert (receipt.recipient_id, receipt.outcome) == (facilitator.id, "unavailable")


async def test_claimed_early_reminder_schedules_one_successor(session, due_plan, monkeypatch):
    # Use the real enqueue and claim paths inside the fixture's rollback transaction.
    eid = due_plan.exercise_id
    queue = f"test_preparation_{eid}"
    monkeypatch.setattr(task_queue, "defer_job", partial(task_queue.defer_job, queue=queue))
    monkeypatch.setattr(task_queue, "AsyncSession", lambda *a, **kw: nullcontext(session))
    conn = await session.connection()
    worker = await conn.scalar(text("SELECT worker_id FROM procrastinate_register_worker_v1()"))
    claim = text(
        "SELECT id FROM procrastinate_fetch_job_v2(ARRAY[CAST(:queue AS varchar)], :worker)"
    )
    finish = text("SELECT procrastinate_finish_job_v1(:id, 'succeeded', false)")
    # Postgres can already claim the job, but the worker is just behind its deadline.
    due = await conn.scalar(text("SELECT now() - interval '1 second'"))
    due_plan.starts_at = due + timedelta(minutes=15)
    await session.flush()
    monkeypatch.setattr(task_queue, "now", lambda: due - timedelta(microseconds=1))
    await notice_service.enqueue(session, due_plan)
    first = await conn.scalar(claim, {"queue": queue, "worker": worker})
    running_key = await conn.scalar(
        text("SELECT queueing_lock FROM procrastinate_jobs WHERE id = :id AND status = 'doing'"),
        {"id": first},
    )
    assert running_key == f"preparation:{eid}:2"
    await task_queue.preparation_reminder(exercise_id=eid, revision=2)
    assert await _notices(session, eid) == []

    waiting = text(
        "SELECT id, task_name, scheduled_at, queueing_lock, args::text AS payload "
        "FROM procrastinate_jobs WHERE queue_name = :queue AND status = 'todo'"
    )
    successor = (await conn.execute(waiting, {"queue": queue})).one()
    assert successor.task_name == task_queue.TASK_PREPARATION_REMINDER
    assert successor.scheduled_at == due
    assert successor.queueing_lock is None
    args = json.loads(successor.payload)
    assert args == {"exercise_id": eid, "revision": 2}
    await conn.execute(finish, {"id": first})
    monkeypatch.setattr(task_queue, "now", lambda: due)
    assert await conn.scalar(claim, {"queue": queue, "worker": worker}) == successor.id
    await task_queue.preparation_reminder(**args)
    await conn.execute(finish, {"id": successor.id})
    assert (await conn.execute(waiting, {"queue": queue})).first() is None
    (receipt,) = await _notices(session, eid)
    assert (receipt.kind, receipt.outcome, receipt.created_at) == ("reminder", "delivered", due)


async def test_overdue_reminder_valid_until_slot_ends(session, due_plan, monkeypatch):
    end = due_plan.starts_at + timedelta(minutes=due_plan.duration_minutes)
    monkeypatch.setattr(task_queue, "now", lambda: end - timedelta(microseconds=1))
    await notice_service.deliver(session, due_plan.exercise_id, 2)
    (receipt,) = await _notices(session, due_plan.exercise_id)
    assert receipt.outcome == "delivered"


@pytest.mark.parametrize("reason", ["stale", "cancelled", "ended"])
async def test_ineligible_job_is_ignored(session, due_plan, monkeypatch, reason):
    queued = AsyncMock()
    monkeypatch.setattr(task_queue, "defer_job_once", queued)
    monkeypatch.setattr(task_queue, "defer_job", queued)
    if reason == "ended":
        end = due_plan.starts_at + timedelta(minutes=due_plan.duration_minutes)
        monkeypatch.setattr(task_queue, "now", lambda: end)
        await notice_service.enqueue(session, due_plan)
    else:
        monkeypatch.setattr(task_queue, "now", lambda: NOW - timedelta(minutes=1))
    if reason == "cancelled":
        due_plan.reminder_minutes = None
        await session.flush()
    await notice_service.deliver(session, due_plan.exercise_id, 1 if reason == "stale" else 2)
    queued.assert_not_awaited()
    assert await _notices(session, due_plan.exercise_id) == []


async def test_job_after_manual_launch_is_ignored(
    session, due_plan, draft_exercise, participant, monkeypatch
):
    monkeypatch.setattr(task_queue, "defer_job", AsyncMock())
    await exercise_service.enrol_member(session, exercise=draft_exercise, user_id=participant.id)
    await exercise_service.transition_state(session, draft_exercise, ExerciseState.active)
    await notice_service.deliver(session, due_plan.exercise_id, 2)
    assert await _notices(session, due_plan.exercise_id) == []


async def test_job_after_deletion_is_ignored(client, session, due_plan, facilitator_token):
    eid = due_plan.exercise_id
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    response = await client.delete(f"/api/exercises/{eid}", headers=headers)
    assert response.status_code == 204
    await notice_service.deliver(session, eid, 2)
    assert await _notices(session, eid) == []


async def test_rehearsal_is_private_and_scoped_to_revision(
    client, session, draft_exercise, facilitator_token, second_facilitator, second_facilitator_token
):
    await exercise_service.enrol_member(
        session, exercise=draft_exercise, user_id=second_facilitator.id
    )
    eid = draft_exercise.id
    url = f"/api/exercises/{eid}/preparation"
    actor = {"Authorization": f"Bearer {second_facilitator_token}"}
    creator = {"Authorization": f"Bearer {facilitator_token}"}
    first = await client.post(f"{url}/rehearse", headers=actor)
    assert first.status_code == 200
    receipt = first.json()
    assert set(receipt) == {"kind", "outcome", "created_at", "revision"}
    assert (receipt["kind"], receipt["outcome"]) == ("rehearsal", "delivered")
    assert receipt["revision"] == 0
    assert (await client.post(f"{url}/rehearse", headers=actor)).json() == receipt
    (stored,) = await _notices(session, eid)
    assert stored.recipient_id == second_facilitator.id
    assert (await client.get(url, headers=actor)).json()["notices"] == [receipt]
    assert (await client.get(url, headers=creator)).json()["notices"] == []
    session.add(ExercisePlan(exercise_id=eid, updated_by=second_facilitator.id))
    await session.commit()
    assert (await client.get(url, headers=actor)).json()["notices"] == []


async def test_both_notice_kinds_roll_back_with_caller(
    session, due_plan, draft_exercise, facilitator
):
    eid = due_plan.exercise_id
    await notice_service.deliver(session, eid, 2)
    await notice_service.rehearse(session, draft_exercise, facilitator, 2)
    assert {row.kind for row in await _notices(session, eid)} == {"reminder", "rehearsal"}
    await session.rollback()
    assert await _notices(session, eid) == []
