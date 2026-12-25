"""Private, exercise-scoped improvement register."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import get_session
from app.dependencies import require_role
from app.models.user import User, UserRole
from app.schemas.improvement import (
    ActionCreate,
    ActionHistoryEntry,
    ActionRead,
    ActionRegister,
    ActionUpdate,
)
from app.services import audit_service, improvement_service
from app.services.access_control import require_exercise_owner

router = APIRouter(prefix="/exercises/{exercise_id}/actions", tags=["improvements"])
FacilitatorDep = Annotated[User, Depends(require_role(UserRole.facilitator))]
SessionDep = Annotated[AsyncSession, Depends(get_session)]
RecordId = Annotated[int, Path(gt=0, le=2_147_483_647)]


@router.get("")
async def list_actions(
    exercise_id: RecordId, current_user: FacilitatorDep, session: SessionDep
) -> ActionRegister:
    await require_exercise_owner(session, exercise_id, current_user)
    return await improvement_service.register(session, exercise_id, current_user)


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_action(
    exercise_id: RecordId, body: ActionCreate, current_user: FacilitatorDep, session: SessionDep
) -> ActionRead:
    exercise = await require_exercise_owner(session, exercise_id, current_user)
    saved = await improvement_service.create(session, exercise, current_user, body)
    audit_service.emit(
        "improvement.create", actor=current_user, target_type="improvement", target_id=saved.id
    )
    return saved


@router.put("/{action_id}")
async def update_action(
    exercise_id: RecordId,
    action_id: RecordId,
    body: ActionUpdate,
    current_user: FacilitatorDep,
    session: SessionDep,
) -> ActionRead:
    await require_exercise_owner(session, exercise_id, current_user)
    saved = await improvement_service.revise(session, exercise_id, action_id, current_user, body)
    if saved.revision != body.revision:
        audit_service.emit(
            "improvement.update",
            actor=current_user,
            target_type="improvement",
            target_id=saved.id,
            reason=f"revision={saved.revision} status={saved.status}",
        )
    return saved


@router.get("/{action_id}/history")
async def history(
    exercise_id: RecordId,
    action_id: RecordId,
    current_user: FacilitatorDep,
    session: SessionDep,
) -> list[ActionHistoryEntry]:
    await require_exercise_owner(session, exercise_id, current_user)
    return await improvement_service.history_for(session, exercise_id, action_id)
