"""Draft timing and count-only conflict checks for exercise preparation."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.preparation import ExercisePlan
from app.models.user import User, UserRole
from app.schemas.preparation import PlanRead, PlanUpdate
from app.services import notice_service


def _zone(timezone: str) -> ZoneInfo:
    try:
        # These system zoneinfo entries can differ between replicas.
        if timezone in {"localtime", "posixrules"} or timezone.startswith(("posix/", "right/")):
            raise ValueError
        return ZoneInfo(timezone)
    except (ValueError, OSError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(422, "Choose a valid IANA timezone.") from exc


def resolve_start(local_start: str, timezone: str, fold: int | None) -> datetime:
    """Return UTC only for wall times that survive a round trip through this zone."""
    zone = _zone(timezone)
    if fold not in (None, 0, 1):
        raise HTTPException(422, "Choose the first or second occurrence.")
    try:
        wall = datetime.fromisoformat(local_start)
        if wall.tzinfo is not None or wall.isoformat(timespec="minutes") != local_start:
            raise ValueError
    except ValueError as exc:
        raise HTTPException(422, "Enter a local start as YYYY-MM-DDTHH:MM.") from exc

    choices = {}
    for occurrence in (0, 1):
        try:
            instant = wall.replace(tzinfo=zone, fold=occurrence).astimezone(UTC)
            local = instant.astimezone(zone)
        except OverflowError as exc:
            raise HTTPException(422, "Start time is out of range.") from exc
        if local.replace(tzinfo=None) == wall:
            choices[local.fold] = instant
    if not choices:
        raise HTTPException(422, "This local time does not exist in the selected timezone.")
    if len(choices) == 1:
        return choices[0]
    if fold is None:
        raise HTTPException(422, "Ambiguous local time. Choose the first or second occurrence.")
    return choices[fold]


def describe(plan: ExercisePlan | None) -> PlanRead:
    start = plan.starts_at if plan else None
    timezone = plan.timezone if plan else "UTC"
    local = start.astimezone(_zone(timezone)) if start else None
    local_start = local.replace(tzinfo=None).isoformat(timespec="minutes") if local else None
    return PlanRead.model_validate(
        {
            "revision": plan.revision if plan else 0,
            "starts_at": start,
            "local_start": local_start,
            "timezone": timezone,
            "fold": local.fold if local else None,
            "duration_minutes": plan.duration_minutes if plan else 60,
            "reminder_minutes": plan.reminder_minutes if plan else None,
            "required_checks": plan.required_checks if plan else [],
        }
    )


async def save(
    session: AsyncSession, exercise: Exercise, actor: User, body: PlanUpdate
) -> ExercisePlan:
    """The caller holds the draft configuration lock until commit."""
    assert exercise.id is not None and actor.id is not None
    plan = await session.get(ExercisePlan, exercise.id, populate_existing=True)
    if body.revision != (plan.revision if plan else 0):
        raise HTTPException(409, "The plan has changed. Reload it before saving.")

    if body.local_start is None:
        _zone(body.timezone)
        if body.reminder_minutes is not None:
            raise HTTPException(422, "Choose a start time before setting a reminder.")
        start = None
    else:
        start = resolve_start(body.local_start, body.timezone, body.fold)
        try:
            # Check that both endpoints fit before persisting the schedule.
            _ = start + timedelta(minutes=body.duration_minutes)
            _ = start - timedelta(minutes=body.reminder_minutes or 0)
        except OverflowError as exc:
            raise HTTPException(422, "Exercise timing is out of range.") from exc

    if plan is None:
        plan = ExercisePlan(exercise_id=exercise.id, updated_by=actor.id)
    elif (
        plan.starts_at == start
        and plan.timezone == body.timezone
        and plan.duration_minutes == body.duration_minutes
        and plan.reminder_minutes == body.reminder_minutes
        and set(plan.required_checks) == set(body.required_checks)
    ):
        return plan

    plan.revision = body.revision + 1
    plan.starts_at = start
    plan.timezone = body.timezone
    plan.duration_minutes = body.duration_minutes
    plan.reminder_minutes = body.reminder_minutes
    plan.required_checks = list[str](body.required_checks)
    plan.updated_by = actor.id
    plan.updated_at = datetime.now(UTC)
    session.add(plan)
    await session.flush()
    await notice_service.enqueue(session, plan)
    return plan


async def conflicts(session: AsyncSession, exercise: Exercise, plan: ExercisePlan) -> int:
    """Count overlapping drafts once each, even with multiple shared participants."""
    if plan.starts_at is None:
        return 0
    confirmed = (
        ExerciseMember.role_at_enrolment == UserRole.participant,
        ExerciseMember.invitation_state == "accepted",
    )
    participants = select(ExerciseMember.user_id).where(
        ExerciseMember.exercise_id == exercise.id, *confirmed
    )
    shared = select(ExerciseMember.exercise_id).where(
        col(ExerciseMember.user_id).in_(participants), *confirmed
    )
    end = plan.starts_at + timedelta(minutes=plan.duration_minutes)
    other_start = col(ExercisePlan.starts_at)
    other_end = other_start + col(ExercisePlan.duration_minutes) * timedelta(minutes=1)
    query = (
        select(func.count())
        .select_from(ExercisePlan)
        .join(Exercise, col(Exercise.id) == col(ExercisePlan.exercise_id))
        .where(
            Exercise.id != exercise.id,
            Exercise.state == ExerciseState.draft,
            other_start < end,
            other_end > plan.starts_at,
            or_(col(Exercise.created_by) == exercise.created_by, col(Exercise.id).in_(shared)),
        )
    )
    return (await session.exec(query)).one()
