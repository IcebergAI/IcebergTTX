"""Private preparation notices. The caller commits both jobs and delivery receipts."""

from datetime import datetime, timedelta

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseState
from app.models.preparation import ExercisePlan, PreparationNotice
from app.models.user import User, UserRole
from app.services import task_queue


def _due_at(plan: ExercisePlan, now: datetime) -> datetime | None:
    if plan.starts_at is None or plan.reminder_minutes is None:
        return None
    if now >= plan.starts_at + timedelta(minutes=plan.duration_minutes):
        return None
    return plan.starts_at - timedelta(minutes=plan.reminder_minutes)


async def enqueue(session: AsyncSession, plan: ExercisePlan) -> None:
    due = _due_at(plan, task_queue.now())
    if due is not None:
        await task_queue.defer_job_once(
            session,
            task_queue.TASK_PREPARATION_REMINDER,
            args={"exercise_id": plan.exercise_id, "revision": plan.revision},
            scheduled_at=due,
            queueing_lock=f"preparation:{plan.exercise_id}:{plan.revision}",
        )


async def recent(
    session: AsyncSession, exercise_id: int, recipient_id: int, revision: int
) -> list[PreparationNotice]:
    statement = (
        select(PreparationNotice)
        .where(
            PreparationNotice.exercise_id == exercise_id,
            PreparationNotice.recipient_id == recipient_id,
            PreparationNotice.revision == revision,
        )
        .order_by(col(PreparationNotice.created_at).desc(), col(PreparationNotice.id).desc())
    )
    return list((await session.exec(statement)).all())


async def _post(
    session: AsyncSession, exercise_id: int, recipient_id: int, revision: int, kind: str
) -> PreparationNotice:
    recipient = await session.get(
        User, recipient_id, with_for_update={"read": True}, populate_existing=True
    )
    # The recipient is the exercise creator or the authenticated actor.
    assert recipient is not None
    available = recipient.is_active and recipient.role == UserRole.facilitator
    # A queueing lock protects only waiting jobs. The receipt also covers replays
    # after a worker has claimed or completed the job, preserving the first outcome.
    statement = (
        pg_insert(PreparationNotice)
        .values(
            exercise_id=exercise_id,
            recipient_id=recipient_id,
            revision=revision,
            kind=kind,
            outcome="delivered" if available else "unavailable",
            created_at=task_queue.now(),
        )
        .on_conflict_do_nothing(index_elements=["exercise_id", "recipient_id", "revision", "kind"])
    )
    await session.exec(statement)
    notices = await recent(session, exercise_id, recipient_id, revision)
    return next(notice for notice in notices if notice.kind == kind)


async def rehearse(
    session: AsyncSession, exercise: Exercise, actor: User, revision: int
) -> PreparationNotice:
    """Use the same inbox for a facilitator's own test on the locked draft."""
    assert exercise.id is not None and actor.id is not None
    return await _post(session, exercise.id, actor.id, revision, "rehearsal")


async def deliver(session: AsyncSession, exercise_id: int, revision: int) -> None:
    """Ignore obsolete jobs after an edit, cancellation, deletion or manual start."""
    exercise = await session.get(
        Exercise, exercise_id, with_for_update=True, populate_existing=True
    )
    if exercise is None or exercise.state != ExerciseState.draft:
        return
    plan = await session.get(
        ExercisePlan, exercise_id, with_for_update=True, populate_existing=True
    )
    if plan is None or plan.revision != revision:
        return
    now = task_queue.now()
    due = _due_at(plan, now)
    if due is None:
        return
    if now < due:
        # The running job still owns this revision's enqueue key. Its successor
        # must not be suppressed as a duplicate if the worker clock is behind.
        await task_queue.defer_job(
            session,
            task_queue.TASK_PREPARATION_REMINDER,
            args={"exercise_id": exercise_id, "revision": revision},
            scheduled_at=due,
        )
        return
    await _post(session, exercise_id, exercise.created_by, revision, "reminder")
