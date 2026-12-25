
from fastapi import HTTPException, status
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.inject import Inject, InjectState
from app.models.inject_comment import InjectComment
from app.models.user import User, UserRole
from app.services import audit_service


def is_actual_facilitator(user: User) -> bool:
    return getattr(user, "actual_role", user.role) == UserRole.facilitator


def is_admin(user: User) -> bool:
    # A real DB column, so it survives role-preview model_copy and is never spoofable.
    return getattr(user, "is_admin", False)


async def get_exercise_or_404(session: AsyncSession, exercise_id: int) -> Exercise:
    exercise = await session.get(Exercise, exercise_id)
    if not exercise:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Exercise not found")
    return exercise


async def is_exercise_member(session: AsyncSession, exercise_id: int, user_id: int) -> bool:
    return (
        await session.exec(
            select(ExerciseMember)
            .where(ExerciseMember.exercise_id == exercise_id)
            .where(ExerciseMember.user_id == user_id)
        )
    ).first() is not None


async def exercise_member_for_user(
    session: AsyncSession, exercise_id: int, user_id: int | None
) -> ExerciseMember | None:
    if user_id is None:
        return None
    return (
        await session.exec(
            select(ExerciseMember)
            .where(ExerciseMember.exercise_id == exercise_id)
            .where(ExerciseMember.user_id == user_id)
        )
    ).first()


async def require_exercise_access(session: AsyncSession, exercise_id: int, user: User) -> Exercise:
    """Read gate: admins, the creator, and members (participants *and* facilitator
    co-facilitators) may view the exercise. Any other facilitator is now denied —
    facilitator access is scoped per-exercise (#12), not global.
    """
    exercise = await get_exercise_or_404(session, exercise_id)
    if is_admin(user):
        return exercise
    if user.id is not None and exercise.created_by == user.id:
        return exercise
    if user.id is not None and await is_exercise_member(session, exercise_id, user.id):
        return exercise
    audit_service.emit(
        "authz.denied",
        result="deny",
        actor=user,
        target_type="exercise",
        target_id=exercise_id,
        reason="not an exercise member",
        severity="warning",
    )
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Exercise access denied")


async def require_exercise_owner(session: AsyncSession, exercise_id: int, user: User) -> Exercise:
    """Mutation gate: only an admin, the creator, or a facilitator co-facilitator
    (a facilitator enrolled as a member) may mutate the exercise (#12).
    """
    exercise = await get_exercise_or_404(session, exercise_id)
    if is_admin(user):
        return exercise
    if user.id is not None and exercise.created_by == user.id:
        return exercise
    if (
        is_actual_facilitator(user)
        and user.id is not None
        and await is_exercise_member(session, exercise_id, user.id)
    ):
        return exercise
    audit_service.emit(
        "authz.denied",
        result="deny",
        actor=user,
        target_type="exercise",
        target_id=exercise_id,
        reason="not exercise owner",
        severity="warning",
    )
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Exercise access denied")


def require_operational_mutability(exercise: Exercise) -> None:
    """Preserve completed exercises as after-action evidence (#127)."""
    if exercise.state == ExerciseState.completed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Completed exercises are immutable; use debrief, summary, or export workflows",
        )


def inject_target_teams(inject: Inject) -> list[str] | None:
    return inject.target_teams


def inject_matches_group(
    inject: Inject, group_id: str | None, user_team: str | None = None
) -> bool:
    """Whether an inject targets the given group.

    A group-scoped inject matches only its exact group. A team-targeted inject
    matches when the group (or, for an explicitly supplied non-exercise context,
    ``user_team``) is in its target list. Runtime visibility uses the materialised
    ExerciseMember group; mutable global User state is not launch authority.
    """
    if inject.group_id is not None:
        return group_id == inject.group_id
    teams = inject_target_teams(inject)
    if teams:
        return group_id in teams or (user_team is not None and user_team in teams)
    return True


async def exercise_group_for_user(
    session: AsyncSession, exercise_id: int, user: User
) -> str | None:
    member = await exercise_member_for_user(session, exercise_id, user.id)
    if member:
        return member.group_id
    if is_actual_facilitator(user) and user.role == UserRole.participant:
        return user.team
    return None


def inject_visible_to(inject: Inject, user: User, group_id: str | None) -> bool:
    """Visibility decision against an already-resolved exercise group.

    Pure, so a list endpoint can resolve the caller's membership once and filter N
    injects without N membership queries (#263).
    """
    return _inject_visible_to_role(inject, user.role, group_id)


def _inject_visible_to_role(inject: Inject, role: str, group_id: str | None) -> bool:
    if role == UserRole.facilitator:
        return True
    if inject.state not in (InjectState.released, InjectState.resolved):
        return False
    if role == UserRole.observer:
        return True
    return inject_matches_group(inject, group_id)


def comment_visible_to(
    comment: InjectComment, inject: Inject | None, role: str, group_id: str | None
) -> bool:
    """Use the same effective role and exercise group for HTTP and live threads."""
    if (
        inject is None
        or inject.id != comment.inject_id
        or inject.exercise_id != comment.exercise_id
    ):
        return False
    if not _inject_visible_to_role(inject, role, group_id):
        return False
    if role in (UserRole.facilitator, UserRole.observer):
        return True
    # An unassigned thread belongs only to unassigned participants.
    return role == UserRole.participant and comment.group_id == group_id


async def is_inject_visible_to_user(session: AsyncSession, inject: Inject, user: User) -> bool:
    if user.role == UserRole.facilitator:
        return True
    if inject.state not in (InjectState.released, InjectState.resolved):
        return False
    if user.role == UserRole.observer:
        return True
    group_id = await exercise_group_for_user(session, inject.exercise_id, user)
    return inject_visible_to(inject, user, group_id)


async def require_inject_visible(session: AsyncSession, inject: Inject, user: User) -> None:
    if not await is_inject_visible_to_user(session, inject, user):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Inject not found")
