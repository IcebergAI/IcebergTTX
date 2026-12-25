"""Exercise preparation. Nothing on this path launches a run or sends an invitation."""

from fastapi import HTTPException
from sqlalchemy import and_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.preparation import ExercisePlan, PreparationNotice
from app.models.user import User
from app.schemas.preparation import AgendaItem, InvitationUpdate, NoticeRead, PreparationRead
from app.services import notice_service, plan_service, preflight_service, roster_service
from app.services.launch_snapshot_service import lock_configuration_owner
from app.services.scenario_service import definition_for_exercise


async def draft(session: AsyncSession, exercise: Exercise, *, lock: bool = False) -> Exercise:
    if lock:
        _, exercise = await lock_configuration_owner(session, exercise)
    if exercise.state != ExerciseState.draft:
        raise HTTPException(409, "Preparation is available only while an exercise is a draft.")
    return exercise


async def read(session: AsyncSession, exercise: Exercise, actor: User) -> PreparationRead:
    assert exercise.id is not None and actor.id is not None
    plan = await session.get(ExercisePlan, exercise.id)
    settings = plan_service.describe(plan)
    definition = await definition_for_exercise(session, exercise.id)
    notices = await notice_service.recent(session, exercise.id, actor.id, settings.revision)
    return PreparationRead(
        exercise_id=exercise.id,
        title=exercise.title,
        plan=settings,
        teams=definition.participant_teams if definition else [],
        members=await preflight_service.members(session, exercise.id),
        sources=await roster_service.sources(session, actor),
        checks=await preflight_service.checks(session, exercise, actor.id, plan),
        notices=[NoticeRead.model_validate(notice) for notice in notices],
    )


async def agenda(session: AsyncSession, actor_id: int) -> list[AgendaItem]:
    """Only show the creator's current draft times and private reminders."""
    rows = await session.exec(
        select(ExercisePlan, PreparationNotice.id)
        .join(Exercise, col(Exercise.id) == ExercisePlan.exercise_id)
        .outerjoin(
            PreparationNotice,
            and_(
                col(PreparationNotice.exercise_id) == ExercisePlan.exercise_id,
                col(PreparationNotice.revision) == ExercisePlan.revision,
                col(PreparationNotice.recipient_id) == actor_id,
                col(PreparationNotice.kind) == "reminder",
                col(PreparationNotice.outcome) == "delivered",
            ),
        )
        .where(
            Exercise.created_by == actor_id,
            Exercise.state == ExerciseState.draft,
            col(ExercisePlan.starts_at).is_not(None),
        )
        .order_by(col(ExercisePlan.starts_at), col(ExercisePlan.exercise_id))
    )
    return [
        AgendaItem(
            exercise_id=plan.exercise_id,
            starts_at=plan.starts_at,
            timezone=plan.timezone,
            reminded=notice_id is not None,
        )
        for plan, notice_id in rows
        if plan.starts_at is not None
    ]


async def invitation(
    session: AsyncSession, exercise_id: int, user_id: int, body: InvitationUpdate
) -> str:
    member = await session.get(
        ExerciseMember, body.member_id, with_for_update=True, populate_existing=True
    )
    if (
        member is None
        or member.exercise_id != exercise_id
        or member.user_id != user_id
        or member.invitation_state != body.expected_state
    ):
        raise HTTPException(409, "The roster or invitation has changed. Reload before updating it.")
    member.invitation_state = body.invitation_state
    await session.flush()
    return member.invitation_state


async def rehearse(session: AsyncSession, exercise: Exercise, actor: User) -> NoticeRead:
    plan = await session.get(ExercisePlan, exercise.id)
    notice = await notice_service.rehearse(session, exercise, actor, plan.revision if plan else 0)
    return NoticeRead.model_validate(notice)
