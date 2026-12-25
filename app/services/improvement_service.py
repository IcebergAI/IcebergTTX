"""Private after-action work. Callers authorise the original exercise first."""

from collections import defaultdict
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException
from sqlalchemy import or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.improvement import ImprovementAction, ImprovementRevision
from app.models.inject import Inject, InjectState
from app.models.user import User
from app.schemas.improvement import (
    ActionCreate,
    ActionHistoryEntry,
    ActionOwner,
    ActionRead,
    ActionRegister,
    ActionRetest,
    ActionUpdate,
)
from app.services.access_control import is_actual_facilitator, is_admin


def _owner_choices(exercise_id: int, actor_id: int | None = None):
    members = select(ExerciseMember.user_id).where(ExerciseMember.exercise_id == exercise_id)
    creator = select(Exercise.created_by).where(Exercise.id == exercise_id)
    # An authorised admin can take responsibility without rewriting a frozen
    # roster. Only the admin themself and existing owners are offered, never
    # the whole directory of administrators.
    assigned = select(ImprovementAction.owner_id).where(
        ImprovementAction.exercise_id == exercise_id
    )
    admin_ids = col(User.id).in_(assigned)
    if actor_id is not None:
        admin_ids = or_(admin_ids, col(User.id) == actor_id)
    return select(User.id, User.display_name).where(
        col(User.is_active).is_(True),
        or_(
            col(User.id).in_(members),
            col(User.id).in_(creator),
            col(User.is_admin).is_(True) & admin_ids,
        ),
    )


def _retest_choices(exercise_id: int, actor: User):
    # Only show runs where this actor also passes the exercise-owner gate.
    original_start = select(Exercise.started_at).where(Exercise.id == exercise_id).scalar_subquery()
    query = select(Exercise.id, Exercise.title).where(
        Exercise.id != exercise_id,
        Exercise.state == ExerciseState.completed,
        col(Exercise.started_at) > original_start,
    )
    if is_admin(actor):
        return query
    created = col(Exercise.created_by) == actor.id
    if not is_actual_facilitator(actor):
        return query.where(created)
    member_ids = select(ExerciseMember.exercise_id).where(ExerciseMember.user_id == actor.id)
    return query.where(or_(created, col(Exercise.id).in_(member_ids)))


def _view(row: ImprovementAction, name: str, eligible: bool) -> ActionRead:
    return ActionRead(
        **row.model_dump(),
        owner_name=name,
        owner_active=eligible,
        overdue=row.status in ("identified", "in_progress")
        and row.due_date < datetime.now(UTC).date(),
    )


async def _rows(session: AsyncSession, exercise_id: int) -> list[ActionRead]:
    # A departed or deactivated owner remains visible until the action is reassigned.
    eligible = _owner_choices(exercise_id).with_only_columns(col(User.id))
    rows = await session.exec(
        select(ImprovementAction, User.display_name, col(ImprovementAction.owner_id).in_(eligible))
        .join(User, col(User.id) == col(ImprovementAction.owner_id))
        .where(ImprovementAction.exercise_id == exercise_id)
        .order_by(col(ImprovementAction.due_date), col(ImprovementAction.id))
    )
    return [_view(row, name, active) for row, name, active in rows]


async def register(session: AsyncSession, exercise_id: int, actor: User) -> ActionRegister:
    owners = await session.exec(
        _owner_choices(exercise_id, actor.id).order_by(User.display_name, col(User.id))
    )
    runs = await session.exec(_retest_choices(exercise_id, actor).order_by(col(Exercise.id).desc()))
    return ActionRegister(
        actions=await _rows(session, exercise_id),
        owners=[ActionOwner(id=uid, name=name) for uid, name in owners if uid is not None],
        retests=[ActionRetest(id=eid, title=title) for eid, title in runs if eid is not None],
    )


async def _history(
    session: AsyncSession, exercise_id: int, action_id: int | None = None
) -> dict[int, list[ActionHistoryEntry]]:
    query = (
        select(ImprovementRevision, User.display_name)
        .join(ImprovementAction, col(ImprovementAction.id) == col(ImprovementRevision.action_id))
        .join(User, col(User.id) == col(ImprovementRevision.actor_id))
        .where(ImprovementAction.exercise_id == exercise_id)
        .order_by(col(ImprovementRevision.action_id), col(ImprovementRevision.revision))
    )
    if action_id is not None:
        query = query.where(ImprovementRevision.action_id == action_id)
    result: dict[int, list[ActionHistoryEntry]] = defaultdict(list)
    for revision, actor_name in await session.exec(query):
        result[revision.action_id].append(
            ActionHistoryEntry(
                revision=revision.revision,
                actor_id=revision.actor_id,
                actor_name=actor_name,
                at=revision.at,
                snapshot=revision.snapshot,
            )
        )
    return result


async def history_for(
    session: AsyncSession, exercise_id: int, action_id: int
) -> list[ActionHistoryEntry]:
    entries = await _history(session, exercise_id, action_id)
    if action_id not in entries:
        raise HTTPException(404, "Action not found")
    return entries[action_id]


async def report_actions(
    session: AsyncSession, exercise_id: int, *, history: bool = False
) -> list[dict[str, Any]]:
    current = await _rows(session, exercise_id)
    changes = await _history(session, exercise_id) if current and history else {}
    actions = []
    for row in current:
        item = row.model_dump(mode="json")
        if history:
            # A later revision could commit between the two export queries.
            item["history"] = [
                entry.model_dump(mode="json")
                for entry in changes[row.id]
                if entry.revision <= row.revision
            ]
        actions.append(item)
    return actions


async def _source(session: AsyncSession, exercise: Exercise, body: ActionCreate) -> str:
    if body.source == "debrief":
        if not body.source_excerpt or body.source_excerpt not in (exercise.debrief_notes or ""):
            raise HTTPException(422, "Select an excerpt from the saved facilitator notes")
        return "Facilitator notes"
    if body.source == "inject":
        title = (
            await session.exec(
                select(Inject.title).where(
                    Inject.id == body.source_inject_id,
                    Inject.exercise_id == exercise.id,
                    col(Inject.state).in_((InjectState.released, InjectState.resolved)),
                    col(Inject.released_at).is_not(None),
                )
            )
        ).one_or_none()
        if title is None:
            raise HTTPException(422, "Choose a released inject from this exercise")
        return f"Inject {body.source_inject_id} · {title}"
    return "After-action report"


async def _save(
    session: AsyncSession, row: ImprovementAction, actor_id: int, name: str
) -> ActionRead:
    row.updated_by = actor_id
    row.updated_at = datetime.now(UTC)
    session.add(row)
    await session.flush()
    saved = _view(row, name, True)
    session.add(
        ImprovementRevision(
            action_id=saved.id,
            revision=saved.revision,
            actor_id=actor_id,
            at=saved.updated_at,
            snapshot=saved.model_dump(mode="json", exclude={"owner_active", "overdue"}),
        )
    )
    await session.commit()
    return saved


async def _owner_name(session: AsyncSession, exercise_id: int, user_id: int, actor_id: int) -> str:
    query = _owner_choices(exercise_id, actor_id).where(User.id == user_id)
    match = (await session.exec(query)).one_or_none()
    if match is None:
        raise HTTPException(422, "Choose an active person from this exercise")
    return match[1]


async def create(
    session: AsyncSession, exercise: Exercise, actor: User, body: ActionCreate
) -> ActionRead:
    assert exercise.id is not None and actor.id is not None
    if exercise.state == ExerciseState.draft:
        raise HTTPException(422, "Start the exercise before recording improvement actions")
    label = await _source(session, exercise, body)
    name = await _owner_name(session, exercise.id, body.owner_id, actor.id)
    row = ImprovementAction(
        exercise_id=exercise.id, updated_by=actor.id, source_label=label, **body.model_dump()
    )
    return await _save(session, row, actor.id, name)


async def revise(
    session: AsyncSession, exercise_id: int, action_id: int, actor: User, body: ActionUpdate
) -> ActionRead:
    assert actor.id is not None
    row = (
        await session.exec(
            select(ImprovementAction)
            .where(ImprovementAction.exercise_id == exercise_id, ImprovementAction.id == action_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Action not found")
    if row.revision != body.revision:
        raise HTTPException(
            409, "This action has changed. Review the latest revision before saving."
        )
    if body.status == "validated" and row.status not in ("closed", "validated"):
        raise HTTPException(422, "Close the action before validating the retest")
    # The reference and facilitator's note are part of the source action.
    # A co-facilitator may retain them during reassignment, but only someone
    # with access to both runs may record a result or newly validate it.
    checking_retest = (
        body.retest_exercise_id != row.retest_exercise_id
        or body.retest_outcome != row.retest_outcome
        or (body.status == "validated" and row.status != "validated")
    )
    if body.retest_exercise_id is not None and checking_retest:
        retest = _retest_choices(exercise_id, actor).where(Exercise.id == body.retest_exercise_id)
        if (await session.exec(retest)).one_or_none() is None:
            raise HTTPException(422, "Choose a later completed exercise you can facilitate")
    name = await _owner_name(session, exercise_id, body.owner_id, actor.id)
    changes = body.model_dump(exclude={"revision"})
    if all(getattr(row, key) == value for key, value in changes.items()):
        return _view(row, name, True)
    row.sqlmodel_update(changes)
    row.revision += 1
    return await _save(session, row, actor.id, name)
