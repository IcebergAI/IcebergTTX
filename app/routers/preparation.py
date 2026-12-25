"""Facilitator preparation and explicit roster confirmation before launch."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import get_session
from app.dependencies import require_role
from app.models.exercise import Exercise, ExerciseState
from app.models.user import User, UserRole
from app.schemas.preparation import (
    AgendaItem,
    Candidate,
    InvitationUpdate,
    NoticeRead,
    PlanUpdate,
    PreparationRead,
    RosterImport,
)
from app.services import audit_service, plan_service, preparation_service, roster_service
from app.services.access_control import require_exercise_owner

router = APIRouter(tags=["preparation"])
BASE = "/exercises/{exercise_id}/preparation"
FacilitatorDep = Annotated[User, Depends(require_role(UserRole.facilitator))]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
RecordId = Annotated[int, Path(gt=0, le=2_147_483_647)]


async def _draft(
    session: AsyncSession, exercise_id: int, actor: User, *, write: bool = False
) -> Exercise:
    exercise = await require_exercise_owner(session, exercise_id, actor)
    draft = await preparation_service.draft(session, exercise, lock=write)
    if write:
        # A co-facilitator may have been removed while we waited for the draft lock.
        await require_exercise_owner(session, exercise_id, actor)
    return draft


async def _source(session: AsyncSession, source_id: int, actor: User) -> Exercise:
    source = await require_exercise_owner(session, source_id, actor)
    if source.state != ExerciseState.completed:
        raise HTTPException(409, "Choose a completed exercise as the roster source.")
    return source


@router.get("/preparation/agenda")
async def agenda(current_user: FacilitatorDep, session: SessionDep) -> list[AgendaItem]:
    assert current_user.id is not None
    return await preparation_service.agenda(session, current_user.id)


@router.get(BASE)
async def preparation(
    exercise_id: RecordId, current_user: FacilitatorDep, session: SessionDep
) -> PreparationRead:
    draft = await _draft(session, exercise_id, current_user)
    return await preparation_service.read(session, draft, current_user)


@router.put(BASE + "/plan")
async def save_plan(
    exercise_id: RecordId, body: PlanUpdate, current_user: FacilitatorDep, session: SessionDep
) -> dict[str, int]:
    draft = await _draft(session, exercise_id, current_user, write=True)
    plan = await plan_service.save(session, draft, current_user, body)
    revision = plan.revision
    await session.commit()
    if revision != body.revision:
        audit_service.emit(
            "preparation.plan",
            actor=current_user,
            target_type="exercise",
            target_id=exercise_id,
            reason=f"revision={revision}",
        )
    return {"revision": revision}


@router.get(BASE + "/roster/{source_id}")
async def preview(
    exercise_id: RecordId, source_id: RecordId, current_user: FacilitatorDep, session: SessionDep
) -> list[Candidate]:
    draft = await _draft(session, exercise_id, current_user)
    source = await _source(session, source_id, current_user)
    return await roster_service.preview(session, draft, source)


@router.post(BASE + "/roster/{source_id}")
async def confirm(
    exercise_id: RecordId,
    source_id: RecordId,
    body: RosterImport,
    current_user: FacilitatorDep,
    session: SessionDep,
) -> dict[str, int]:
    draft = await _draft(session, exercise_id, current_user, write=True)
    source = await _source(session, source_id, current_user)
    added = await roster_service.confirm(session, draft, source, body)
    await session.commit()
    if added:
        audit_service.emit(
            "preparation.enrol",
            actor=current_user,
            target_type="exercise",
            target_id=exercise_id,
            reason=f"source={source_id} count={added}",
        )
    return {"added": added}


@router.put(BASE + "/members/{user_id}/invitation")
async def update_invitation(
    exercise_id: RecordId,
    user_id: RecordId,
    body: InvitationUpdate,
    current_user: FacilitatorDep,
    session: SessionDep,
) -> dict[str, str]:
    await _draft(session, exercise_id, current_user, write=True)
    state = await preparation_service.invitation(session, exercise_id, user_id, body)
    await session.commit()
    if state != body.expected_state:
        audit_service.emit(
            "preparation.invitation",
            actor=current_user,
            target_type="exercise",
            target_id=exercise_id,
            reason=f"member={body.member_id} state={state}",
        )
    return {"invitation_state": state}


@router.post(BASE + "/rehearse")
async def rehearse(
    exercise_id: RecordId, current_user: FacilitatorDep, session: SessionDep
) -> NoticeRead:
    draft = await _draft(session, exercise_id, current_user, write=True)
    result = await preparation_service.rehearse(session, draft, current_user)
    await session.commit()
    return result
