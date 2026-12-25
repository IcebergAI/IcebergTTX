"""Reuse selected members from a completed run. The router authorises both exercises
and locks the destination draft before confirmation, then commits the whole batch.
"""

from fastapi import HTTPException
from sqlalchemy import and_, or_
from sqlalchemy.orm import aliased
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.user import User, UserRole
from app.schemas.preparation import Candidate, RosterImport, RosterSource
from app.services import exercise_service
from app.services.access_control import is_actual_facilitator, is_admin

_ELIGIBLE = (UserRole.participant, UserRole.observer)


async def sources(session: AsyncSession, actor: User) -> list[RosterSource]:
    query = select(Exercise.id, Exercise.title).where(Exercise.state == ExerciseState.completed)
    if not is_admin(actor):
        owned = col(Exercise.created_by) == actor.id
        if is_actual_facilitator(actor):
            enrolled = select(ExerciseMember.exercise_id).where(ExerciseMember.user_id == actor.id)
            owned = or_(owned, col(Exercise.id).in_(enrolled))
        query = query.where(owned)
    rows = await session.exec(query.order_by(col(Exercise.id).desc()))
    result = []
    for run_id, title in rows:
        assert run_id is not None
        result.append(RosterSource(id=run_id, title=title))
    return result


def _candidates(exercise: Exercise, source: Exercise):
    destination = aliased(ExerciseMember)
    return (
        select(User, ExerciseMember, destination)
        .join_from(ExerciseMember, User)
        .outerjoin(
            destination,
            and_(
                col(destination.exercise_id) == exercise.id,
                col(destination.user_id) == col(User.id),
            ),
        )
        .where(
            ExerciseMember.exercise_id == source.id,
            col(ExerciseMember.role_at_enrolment).in_(_ELIGIBLE),
            col(User.role).in_(_ELIGIBLE),
            col(User.is_active).is_(True),
            col(User.is_admin).is_(False),
        )
        .execution_options(populate_existing=True)
    )


async def preview(session: AsyncSession, exercise: Exercise, source: Exercise) -> list[Candidate]:
    query = _candidates(exercise, source).order_by(col(User.display_name), col(User.id))
    rows = await session.exec(query)
    return [
        Candidate(
            user_id=member.user_id,
            name=user.display_name,
            prior_role=member.role_at_enrolment,
            role=user.role,
            prior_group_id=member.group_id,
            already_enrolled=enrolled is not None,
        )
        for user, member, enrolled in rows
    ]


async def confirm(
    session: AsyncSession, exercise: Exercise, source: Exercise, body: RosterImport
) -> int:
    choices = {choice.user_id: choice for choice in body.members}
    if not choices or len(choices) != len(body.members):
        raise HTTPException(422, "Select at least one person and select each person only once")

    # Hold the current roles and active flags stable until the router commits.
    query = (
        _candidates(exercise, source)
        .where(col(User.id).in_(list(choices)))
        .order_by(col(User.id))
        .with_for_update(read=True, of=[User, ExerciseMember])
    )
    rows = (await session.exec(query)).all()
    if len(rows) != len(choices):
        raise HTTPException(409, "A selected person is not eligible for this roster")

    teams = await exercise_service.scenario_group_ids(session, exercise)
    additions = []
    for user, member, enrolled in rows:
        choice = choices[member.user_id]
        if user.role != choice.role:
            raise HTTPException(409, "A selected person's role changed. Review the roster again")
        if choice.group_id is not None and choice.group_id not in teams:
            raise HTTPException(422, "Choose a valid destination team or leave unassigned")
        if enrolled is None:
            additions.append(choice)
        elif enrolled.role_at_enrolment != choice.role or enrolled.group_id != choice.group_id:
            raise HTTPException(409, "An existing enrolment has a different role or team")

    for choice in additions:
        await exercise_service.enrol_member(
            session,
            exercise=exercise,
            user_id=choice.user_id,
            group_id=choice.group_id,
            explicit_unassigned=choice.group_id is None,
            commit=False,
        )
    return len(additions)
