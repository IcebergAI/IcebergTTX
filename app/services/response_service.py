
from collections.abc import Sequence

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseState
from app.models.inject import Inject, InjectState
from app.models.response import Response
from app.schemas.api import ExerciseProgressionPublic, ResponsePublic
from app.schemas.scenario_json import InjectNode, ScenarioDefinition
from app.services.access_control import inject_matches_group
from app.services.domain_events import ResponseSubmitted, dispatch, record
from app.services.scenario_service import (
    definition_for_exercise,
    get_inject_node,
    get_next_inject_ids,
    resolve_branch,
)


def response_validation_error(
    node: InjectNode | None,
    *,
    content: str,
    selected_option: str | None,
) -> str | None:
    """Return a field-specific error when a response does not satisfy its inject.

    Option-bearing injects always require an exact option ID from their scenario
    node. ``free_text_response`` controls whether those injects additionally
    require prose; injects without options always remain free-text responses.
    """
    option_ids = {option.id for option in node.options} if node else set()

    if option_ids:
        if not selected_option:
            return "selected_option is required for this inject"
        if selected_option not in option_ids:
            return "selected_option is not valid for this inject"
    elif selected_option is not None:
        return "selected_option is not valid for this inject"

    content_required = node is None or not option_ids or node.free_text_response
    if content_required and not content.strip():
        return "content is required for this inject"
    return None


def response_next_inject_ids(
    definition: ScenarioDefinition,
    scenario_node_id: str,
    selected_option: str | None,
) -> list[str]:
    """Resolve one selected branch, or the successor of a non-branching node."""
    node = get_inject_node(definition, scenario_node_id)
    if node is None:
        return []
    if node.options:
        if not selected_option:
            return []
        next_id = resolve_branch(definition, scenario_node_id, selected_option)
        return [next_id] if next_id else []
    if selected_option is not None:
        return []
    return get_next_inject_ids(definition, scenario_node_id)


async def submit_response(
    session: AsyncSession,
    *,
    inject_id: int,
    exercise_id: int,
    user_id: int,
    content: str,
    selected_option: str | None = None,
    group_id: str | None = None,
) -> tuple[Response, list[dict]]:
    """
    Save a response. Returns (response, next_inject_ids) where next_inject_ids
    is the list of valid next scenario nodes given the selected option (empty for
    free-text only responses or leaf nodes).
    """
    # A pause or completion can win after the router's check (#368). FOR SHARE
    # permits concurrent answers but keeps the exercise active through this commit.
    exercise = await session.get(
        Exercise, exercise_id, with_for_update={"read": True}, populate_existing=True
    )
    if exercise is None or exercise.state != ExerciseState.active:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Responses can only be submitted while the exercise is active",
        )
    response = Response(
        inject_id=inject_id,
        exercise_id=exercise_id,
        user_id=user_id,
        group_id=group_id,
        content=content,
        selected_option=selected_option,
    )
    session.add(response)
    try:
        await session.flush()

        next_ids = await compute_next_inject_ids(
            session, exercise_id, inject_id, selected_option
        )
        inject = await session.get(Inject, inject_id)
        assert inject is not None
        from app.services.progression_service import resolve_response_progression

        await resolve_response_progression(
            session,
            inject=inject,
            group_id=group_id,
            actor_id=user_id,
            # The guard looks like it hides a multi-successor case, but there isn't one:
            # response_next_inject_ids resolves at most one id on every path. A null cursor
            # therefore means a genuine dead end (a leaf, or an option going nowhere), so
            # there is nothing downstream for #218's re-arm to reach.
            next_node_id=next_ids[0] if len(next_ids) == 1 else None,
        )
        # Inside the transaction: the IntegrityError branch below rolls back, which
        # discards this — so a duplicate submission cannot broadcast. That used to be
        # guaranteed only by the broadcast sitting after the try block.
        assert response.id is not None
        record(session, ResponseSubmitted(exercise_id=exercise_id, response_id=response.id))
        # A response is the only thing that advances a progression cursor, and a cursor
        # advance is the only thing that unlocks a scheduled inject the team had not
        # reached (#218). Enqueued here, in the response's own transaction: the release
        # job exists if and only if the cursor advance it depends on committed, which is
        # the race the previous post-commit version had to coordinate around by hand.
        from app.services.schedule_service import arm_cursor_reached_injects

        await arm_cursor_reached_injects(session, exercise)
        if exercise.llm_enabled:
            from app.services.llm_service import queue_llm_pipeline

            # The assessment and the response share one commit. A duplicate
            # queueing lock is handled inside queue_llm_pipeline's savepoint.
            await queue_llm_pipeline(session, response.id, inject_id, exercise_id)
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Response already submitted for this inject",
        ) from exc
    except Exception:
        await session.rollback()
        raise
    await session.refresh(response)
    await dispatch(session)

    return response, await pending_next_injects(session, exercise_id, next_ids, group_id)


async def compute_next_inject_ids(
    session: AsyncSession,
    exercise_id: int,
    inject_id: int,
    selected_option: str | None,
) -> list[str]:
    definition = await definition_for_exercise(session, exercise_id)
    if not definition:
        return []

    inject = await session.get(Inject, inject_id)
    if not inject or not inject.scenario_node_id:
        return []

    return response_next_inject_ids(definition, inject.scenario_node_id, selected_option)


async def response_next_inject_suggestions_bulk(
    session: AsyncSession, exercise_id: int, responses: Sequence[Response]
) -> dict[int, list[dict]]:
    """Suggestions for a whole response list, at a query cost that does not grow (#263).

    The per-response helper reloaded the scenario definition, fetched the response's
    inject, and scanned the exercise's entire pending set — once *per row*. On a long
    exercise that is hundreds of queries every time a facilitator opens the dashboard.
    Everything it needs is the same for every row, so load it once and resolve the
    rest in memory.
    """
    if not responses:
        return {}
    definition = await definition_for_exercise(session, exercise_id)
    injects = (
        await session.exec(select(Inject).where(Inject.exercise_id == exercise_id))
    ).all()
    by_id = {inject.id: inject for inject in injects}
    pending = [inject for inject in injects if inject.state == InjectState.pending]

    suggestions: dict[int, list[dict]] = {}
    for response in responses:
        if response.id is None:
            continue
        inject = by_id.get(response.inject_id)
        if definition is None or inject is None or not inject.scenario_node_id:
            suggestions[response.id] = []
            continue
        node_ids = response_next_inject_ids(
            definition, inject.scenario_node_id, response.selected_option
        )
        suggestions[response.id] = select_next_injects(pending, node_ids, response.group_id)
    return suggestions


async def pending_next_injects(
    session: AsyncSession,
    exercise_id: int,
    scenario_node_ids: list[str],
    group_id: str | None,
) -> list[dict]:
    if not scenario_node_ids:
        return []
    injects = (
        await session.exec(
            select(Inject)
            .where(Inject.exercise_id == exercise_id)
            .where(Inject.state == InjectState.pending)
        )
    ).all()
    return select_next_injects(injects, scenario_node_ids, group_id)


def select_next_injects(
    pending: Sequence[Inject],
    scenario_node_ids: list[str],
    group_id: str | None,
) -> list[dict]:
    """Order and filter already-loaded pending injects against a branch result."""
    if not scenario_node_ids:
        return []
    ordered_ids = {node_id: i for i, node_id in enumerate(scenario_node_ids)}
    matches = [
        inject
        for inject in pending
        if inject.scenario_node_id in ordered_ids and inject_matches_group(inject, group_id)
    ]
    matches.sort(key=lambda inject: ordered_ids.get(inject.scenario_node_id or "", 9999))
    return [_next_inject_payload(inject) for inject in matches]




def response_payload(
    r: Response,
    next_injects: list[dict] | None = None,
    progression: dict | None = None,
) -> dict:
    """Canonical response serialization (HTTP + WS) via the ResponsePublic schema (#31)."""
    assert r.id is not None
    model = ResponsePublic(
        id=r.id,
        inject_id=r.inject_id,
        exercise_id=r.exercise_id,
        user_id=r.user_id,
        group_id=r.group_id,
        content=r.content,
        selected_option=r.selected_option,
        submitted_at=r.submitted_at.isoformat(),
        assessment_id=r.assessment_id,
        next_injects=next_injects,
        next_inject_ids=(
            [item["scenario_node_id"] for item in next_injects]
            if next_injects is not None
            else None
        ),
        progression=(
            ExerciseProgressionPublic.model_validate(progression) if progression else None
        ),
    )
    return model.model_dump(mode="json")


def _next_inject_payload(inject: Inject) -> dict:
    return {
        "id": inject.id,
        "scenario_node_id": inject.scenario_node_id,
        "title": inject.title,
        "group_id": inject.group_id,
    }
