import asyncio
import hashlib
import json
import logging
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.report_summary import ExecutiveSummary
from app.schemas.api import AssessmentPublic, ExecutiveSummaryPublic, SuggestedInjectPublic
from app.services import llm_settings_service
from app.services.domain_events import (
    InjectSuggested,
    ResponseAssessed,
    SummaryGenerated,
    dispatch,
    record,
)
from app.services.llm.base import COMPLETION_TIMEOUT_SECONDS
from app.services.llm.service import active_provider
from app.services.team_service import validate_team_ids

logger = logging.getLogger(__name__)

_MAX_LLM_TEXT = 12_000
_MAX_LLM_TITLE = 300
_MAX_LLM_TEAMS = 100


class AssessmentOutput(BaseModel):
    """Strict, untrusted provider response for a participant assessment."""

    model_config = ConfigDict(extra="forbid")
    assessment_text: str = Field(min_length=1, max_length=_MAX_LLM_TEXT)
    decision_quality: Literal["good", "adequate", "poor"] | None = None
    recommended_branch_option_id: str | None = Field(default=None, max_length=200)


class SuggestedInjectOutput(BaseModel):
    """Strict, untrusted provider response for a suggested inject."""

    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=_MAX_LLM_TITLE)
    content: str = Field(min_length=1, max_length=_MAX_LLM_TEXT)
    target_teams: list[str] | None = Field(default=None, max_length=_MAX_LLM_TEAMS)


_ASSESSMENT_SYSTEM = (
    "You are an expert tabletop exercise facilitator. "
    "Assess participant responses concisely and constructively. "
    "Reply only with valid JSON."
)

_SUGGESTION_SYSTEM = (
    "You are an expert tabletop exercise facilitator. "
    "Suggest realistic, challenging follow-up injects that build on participant decisions. "
    "Reply only with valid JSON."
)

_SUMMARY_SYSTEM = (
    "You are an expert tabletop exercise facilitator writing the executive summary of an "
    "after-action report for senior leadership. Be concise, factual, and constructive: "
    "cover what happened, how key decisions were made, and the main strengths and areas "
    "for improvement. Reply with plain prose (2-3 short paragraphs) — no JSON, no headings."
)


# Character budgets apply only to provider copies. Both prompt families leave
# room within 32,000 characters for the system message, headings and instructions.
_OMITTED = " … [omitted] … "


def _excerpt(text: str, limit: int) -> str:
    """Keep the initial rationale and final decision in long answers."""
    if len(text) <= limit:
        return text
    available = limit - len(_OMITTED)
    head = available // 2
    return text[:head] + _OMITTED + text[-(available - head):]


def _bounded_join(rows: Iterable[str], limit: int, separator: str = "\n") -> str:
    """Stop consuming rows once this section is full."""
    parts: list[str] = []
    remaining = limit
    for row in rows:
        size = len(row) + (len(separator) if parts else 0)
        if size > remaining:
            if remaining > len(_OMITTED) + len(separator):
                parts.append(row[:remaining - len(_OMITTED) - len(separator)])
            return separator.join(parts)[:limit - len(_OMITTED)] + _OMITTED
        parts.append(row)
        remaining -= size
    return separator.join(parts)


def _scenario_summary(definition) -> str:
    # Keep the team catalogue valid JSON and never invent a shortened team ID.
    teams: list[str] = []
    remaining = 2_000
    omitted = ""
    for team in definition.participant_teams:
        entry = json.dumps({"id": team.id, "label": team.label}, ensure_ascii=False)
        if len(entry) > remaining:
            omitted = "\nAdditional participant teams omitted."
            break
        teams.append(entry)
        remaining -= len(entry) + 2
    return (
        f"Scenario: {_excerpt(definition.title, 500)}\n"
        f"{_excerpt(definition.description or '', 2_500)}\n"
        f"Participant teams: [{', '.join(teams)}]{omitted}"
    )


def _inject_summary(inject, node) -> str:
    lines = [f"Inject: {_excerpt(inject.title, 500)}", _excerpt(inject.content, 4_500)]
    if node and node.options:
        options = (f"{o.id}={o.label}" for o in node.options)
        lines.append("Options: " + _bounded_join(options, 2_000, "; "))
    if node and node.expected_actions:
        lines.append("Expected actions: " + _bounded_join(node.expected_actions, 1_000, "; "))
    return "\n".join(lines)


async def _call(provider, system: str, cached_context: str, user_prompt: str) -> str:
    """Bound the entire completion, including connection setup and response reads."""
    async with asyncio.timeout(COMPLETION_TIMEOUT_SECONDS):
        return await provider.complete(
            system, cached_context, user_prompt, llm_settings_service.get_config().llm_max_tokens
        )


def _build_context(inject, definition, response) -> tuple[str, str]:
    """Shared LLM prompt context for assess/suggest: the cached scenario+inject
    summary (the prefix-cacheable block) and the optional selected-option line."""
    node = next((n for n in definition.injects if n.id == inject.scenario_node_id), None)
    cached = _scenario_summary(definition) + "\n\n" + _inject_summary(inject, node)
    selected_line = (
        f"\nSelected option: {_excerpt(response.selected_option, 1_000)}"
        if response.selected_option else ""
    )
    return cached, selected_line


def _parse_json(text: str, fallback: dict) -> dict:
    """Parse an LLM JSON object; return ``fallback`` for malformed/non-object output."""
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else fallback
    except json.JSONDecodeError:
        return fallback


def _validated_suggested_target_teams(value: object, definition) -> list[str] | None:
    """Validate untrusted provider audiences against the scenario's team catalog."""
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(team, str) for team in value):
        raise ValueError("LLM target_teams must be a list of team id strings or null")
    return validate_team_ids(value, definition, field="LLM target_teams")


async def _existing_assessment(session, response, *, repair=False):
    """The unique response_id is authoritative even if a legacy pointer is missing."""
    from app.models.assessment import ResponseAssessment

    existing = (
        await session.exec(
            select(ResponseAssessment).where(ResponseAssessment.response_id == response.id)
        )
    ).one_or_none()
    if repair and existing is not None and response.assessment_id != existing.id:
        response.assessment_id = existing.id
        await session.commit()
    return existing


async def _existing_suggestion(session, response_id):
    from app.models.suggested_inject import SuggestedInject

    # A facilitator's rejection or approval is final too.
    return (
        await session.exec(
            select(SuggestedInject).where(SuggestedInject.triggered_by_response_id == response_id)
        )
    ).one_or_none()


def _needs_suggestion(definition, inject) -> bool:
    from app.services.scenario_service import get_inject_node

    if not definition or not inject.scenario_node_id:
        return False
    node = get_inject_node(definition, inject.scenario_node_id)
    return bool(node and node.free_text_response)


async def _response_needs_suggestion(session: AsyncSession, response) -> bool:
    from app.models.inject import Inject
    from app.services.scenario_service import definition_for_exercise

    inject = await session.get(Inject, response.inject_id)
    if not inject or inject.exercise_id != response.exercise_id or not inject.scenario_node_id:
        return False
    definition = await definition_for_exercise(session, response.exercise_id)
    return _needs_suggestion(definition, inject)


async def assessment_pipeline_complete(session: AsyncSession, response) -> bool:
    """Manual retries should enqueue only unfinished work for the launched scenario."""
    if await _existing_assessment(session, response, repair=True) is None:
        return False
    if await _existing_suggestion(session, response.id) is not None or active_provider() is None:
        return True
    return not await _response_needs_suggestion(session, response)


FollowUpStatus = Literal["unavailable", "not_applicable", "running", "complete", "retryable"]


def _assessment_key(response_id: int) -> str:
    return f"assess:{response_id}"


async def follow_up_status(
    session: AsyncSession, response, *, llm_enabled: bool
) -> FollowUpStatus:
    """Inspect one saved assessment on demand, without repairing pointers or queueing work."""
    from app.services import task_queue

    if not llm_enabled:
        return "unavailable"
    if await _existing_assessment(session, response) is None:
        return "not_applicable"
    if not await _response_needs_suggestion(session, response):
        return "not_applicable"
    # Read the result after the queue. A worker finishing between the reads
    # must not make a just-saved suggestion look retryable.
    running = await task_queue.job_in_flight(session, _assessment_key(response.id))
    if await _existing_suggestion(session, response.id) is not None:
        return "complete"
    if active_provider() is None:
        return "unavailable"
    return "running" if running else "retryable"


async def _assess_response_result(session, response, inject, definition, *, worker_owned=False):
    """Return the assessment plus whether this invocation created it."""
    existing = await _existing_assessment(session, response, repair=worker_owned)
    if existing is not None:
        return existing, False
    return await _create_assessment(
        session, response, inject, definition, worker_owned=worker_owned
    )


async def _create_assessment(session, response, inject, definition, *, worker_owned):
    from app.models.assessment import ResponseAssessment

    response_id = response.id
    assert response_id is not None
    provider = active_provider()
    if provider is None:
        return None, False

    cached, selected_line = _build_context(inject, definition, response)
    user_prompt = (
        f"Participant response:\n{_excerpt(response.content, 15_000)}{selected_line}\n\n"
        "Assess this response. Reply as JSON with keys: "
        "\"assessment_text\" (2-3 sentence narrative), "
        "\"decision_quality\" (\"good\", \"adequate\", or \"poor\"), "
        "\"recommended_branch_option_id\" (option id string or null)."
    )

    # Only the dedicated worker owns this read transaction. Its session uses
    # expire_on_commit=False, so the loaded inputs remain available for the write.
    if worker_owned:
        await session.commit()
    text = await _call(provider, _ASSESSMENT_SYSTEM, cached, user_prompt)
    data = _parse_json(text, {
        "assessment_text": text,
        "decision_quality": None,
        "recommended_branch_option_id": None,
    })

    try:
        output = AssessmentOutput.model_validate(data)
    except ValidationError:
        output = AssessmentOutput(
            assessment_text=(text.strip() or "Provider returned invalid assessment")[:_MAX_LLM_TEXT]
        )
    option_ids = {option.id for option in node.options} if (node := next(
        (item for item in definition.injects if item.id == inject.scenario_node_id), None
    )) else set()
    if output.recommended_branch_option_id not in option_ids:
        output = output.model_copy(update={"recommended_branch_option_id": None})

    assessment = ResponseAssessment(
        response_id=response_id,
        llm_model=provider.llm_model_label,
        assessment_text=output.assessment_text,
        decision_quality=output.decision_quality,
        recommended_branch_option_id=output.recommended_branch_option_id,
    )
    session.add(assessment)
    try:
        await session.flush()
        assert assessment.id is not None
        response.assessment_id = assessment.id
        session.add(response)
        # Recorded only on the create path, inside its transaction. The IntegrityError
        # branch below rolls back, which discards it — so a replayed pipeline that finds
        # an existing assessment cannot re-broadcast. That "created" flag used to be the
        # only thing standing between a retry and a duplicate frame.
        record(
            session,
            ResponseAssessed(
                exercise_id=inject.exercise_id,
                response_id=response_id,
                assessment_id=assessment.id,
            ),
        )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = (
            await session.exec(
                select(ResponseAssessment).where(
                    ResponseAssessment.response_id == response_id
                )
            )
        ).one_or_none()
        if existing is not None:
            return existing, False
        raise
    except Exception:
        await session.rollback()
        raise
    await session.refresh(assessment)
    # Dispatch where we commit (#212). Doing it here rather than in the pipeline also keeps
    # the assessment frame off the critical path of the *suggestion*'s provider call below,
    # which can take seconds.
    await dispatch(session)

    return assessment, True


async def assess_response(session, response, inject, definition):
    assessment, _ = await _assess_response_result(session, response, inject, definition)
    return assessment


async def _suggest_inject_result(
    session, response, inject, exercise, definition, *, worker_owned=False
):
    """Return the suggestion plus whether this invocation created it."""
    from app.models.suggested_inject import SuggestedInject

    response_id = response.id
    assert response_id is not None
    existing = await _existing_suggestion(session, response_id)
    if existing is not None:
        return existing, False

    provider = active_provider()
    if provider is None:
        return None, False

    cached, selected_line = _build_context(inject, definition, response)
    user_prompt = (
        f"Participant response:\n{_excerpt(response.content, 15_000)}{selected_line}\n\n"
        "Suggest a follow-up inject. Reply as JSON with keys: "
        "\"title\" (short string), "
        "\"content\" (inject body text), "
        '"target_teams" (a non-empty list of exact, case-sensitive id values from Participant '
        'teams, never labels, or null to address all participants). If there are no teams, '
        'use null.'
    )

    # Assessment dispatch and the suggestion lookup opened a new read transaction.
    if worker_owned:
        await session.commit()
    text = await _call(provider, _SUGGESTION_SYSTEM, cached, user_prompt)
    data = _parse_json(text, {"title": "Follow-up inject", "content": text, "target_teams": None})
    try:
        output = SuggestedInjectOutput.model_validate(data)
    except ValidationError:
        output = SuggestedInjectOutput(
            title="Follow-up inject",
            content=(text.strip() or "Provider returned invalid suggestion")[:_MAX_LLM_TEXT],
            # A fallback body must never turn a targeted suggestion into a broadcast.
            target_teams=data.get("target_teams"),
        )
    target_teams = _validated_suggested_target_teams(output.target_teams, definition)
    suggested = SuggestedInject(
        exercise_id=exercise.id,
        triggered_by_response_id=response_id,
        title=output.title,
        content=output.content,
        target_teams=target_teams,
        llm_model=provider.llm_model_label,
    )
    session.add(suggested)
    try:
        await session.flush()
        assert suggested.id is not None
        record(
            session,
            InjectSuggested(exercise_id=exercise.id, suggested_id=suggested.id),
        )
        await session.commit()
    except IntegrityError:
        await session.rollback()
        existing = await _existing_suggestion(session, response_id)
        if existing is not None:
            return existing, False
        raise
    except Exception:
        await session.rollback()
        raise
    await session.refresh(suggested)
    await dispatch(session)

    return suggested, True


async def suggest_inject(session, response, inject, exercise, definition):
    suggested, _ = await _suggest_inject_result(
        session, response, inject, exercise, definition
    )
    return suggested


async def run_llm_pipeline(response_id: int, inject_id: int, exercise_id: int) -> None:
    """Background task: assess response and optionally suggest a follow-up inject."""
    try:
        return await _run_llm_pipeline(response_id, inject_id, exercise_id)
    except Exception:
        failure = RuntimeError("LLM assessment pipeline failed")
    # Raise outside the handler so the queue cannot log the original exception chain.
    raise failure


async def queue_llm_pipeline(
    session: AsyncSession, response_id: int, inject_id: int, exercise_id: int
) -> bool:
    """Queue one assessment per response; return whether a job was created.

    One key covers pending and running work across replicas (#213). A manual
    retry after failure reuses any assessment or suggestion already saved.
    """
    from app.services import task_queue

    return await task_queue.defer_job_once(
        session,
        task_queue.TASK_ASSESS_RESPONSE,
        queueing_lock=_assessment_key(response_id),
        args={
            "response_id": response_id,
            "inject_id": inject_id,
            "exercise_id": exercise_id,
        },
    )


async def _run_llm_pipeline(response_id: int, inject_id: int, exercise_id: int) -> None:
    from app.models.exercise import Exercise
    from app.models.inject import Inject
    from app.models.response import Response
    from app.services.scenario_service import definition_for_exercise

    async with AsyncSession(engine, expire_on_commit=False) as session:
        response = await session.get(Response, response_id)
        inject = await session.get(Inject, inject_id)
        exercise = await session.get(Exercise, exercise_id)
        if not (
            response
            and inject
            and exercise
            and exercise.scenario_id
            and exercise.llm_enabled
        ):
            return
        if (
            response.exercise_id != exercise_id
            or response.inject_id != inject_id
            or inject.exercise_id != exercise_id
        ):
            return

        # These stages commit independently. A retry can reuse the assessment
        # and still owe a suggestion after a failed second provider call.
        assessment = await _existing_assessment(session, response, repair=True)
        if active_provider() is None:
            logger.info("LLM pipeline skipped: no AI provider configured (LLM_PROVIDER)")
            return

        definition = await definition_for_exercise(session, exercise_id)
        if definition is None:
            return

        if assessment is None:
            _, created = await _create_assessment(
                session, response, inject, definition, worker_owned=True
            )
            if not created:
                # A concurrent winner owns the suggestion. Rollback expired our inputs.
                return
        if _needs_suggestion(definition, inject):
            await _suggest_inject_result(
                session, response, inject, exercise, definition, worker_owned=True
            )


def _build_summary_context(report: dict) -> tuple[str, str]:
    """Cacheable scenario block + the per-run decision/comms/debrief prompt."""
    sc = report["scenario"]
    teams = _bounded_join((t["label"] for t in report["teams"]), 2_000, ", ")
    cached = (
        f"Scenario: {_excerpt(sc['title'], 500)}\n{_excerpt(sc['description'] or '', 2_500)}\n"
        f"Participant teams: {teams or 'All participants'}"
    )

    def decision_lines() -> Iterable[str]:
        for inj in report["injects"]:
            yield f"Inject '{_excerpt(inj['title'], 500)}':"
            for r in inj["responses"]:
                q = f" [{r['decision_quality']}]" if r["decision_quality"] else ""
                yield f"- {_excerpt(r['author'], 300)}{q}: {_excerpt(r['content'], 2_000)}"

    decisions = _bounded_join(decision_lines(), 15_000)
    comms = _bounded_join(
        (f"- [{c['direction']}] {_excerpt(c['subject'], 500)}" for c in report["communications"]),
        4_000,
    )
    debrief = _excerpt(report["debrief"]["debrief_notes"] or "None", 5_000)
    user_prompt = (
        "Write the executive summary for this exercise.\n\n"
        f"Decisions:\n{decisions or 'None recorded'}\n\n"
        f"Communications:\n{comms or 'None'}\n\n"
        f"Facilitator observations:\n{debrief}"
    )
    return cached, user_prompt


def _summary_revision(row: ExecutiveSummary | None) -> str | None:
    """Identify the saved revision without copying report text into the job table."""
    if row is None:
        return None
    # Repeated saves leave generated_at unchanged and edited=True.
    content = json.dumps([row.id, row.generated_at.isoformat(), row.edited, row.summary_text])
    return hashlib.sha256(content.encode()).hexdigest()


async def generate_executive_summary(
    session, exercise_id: int, *, worker_owned=False, requested_revision: str | None = None
):
    """Replace only the revision the facilitator asked to redraft."""
    from app.services.report_service import build_report, executive_summary_for_exercise

    provider = active_provider()
    if provider is None:
        return None

    previous = await executive_summary_for_exercise(session, exercise_id)
    revision = _summary_revision(previous)
    if worker_owned and revision != requested_revision:
        # An edit while queued, a retried job that already saved, or an old
        # unversioned job targeting an existing summary. Avoid a provider call.
        return previous
    report = await build_report(session, exercise_id)
    if report is None:
        return None

    cached, user_prompt = _build_summary_context(report)
    if worker_owned:
        await session.commit()
    text = (await _call(provider, _SUMMARY_SYSTEM, cached, user_prompt)).strip()

    # Read fresh values even if the worker identity map still holds the first
    # snapshot. Only this short write transaction locks a row.
    existing = (
        await session.exec(
            select(ExecutiveSummary)
            .where(ExecutiveSummary.exercise_id == exercise_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).first()
    if _summary_revision(existing) != revision:
        return existing
    if existing is not None:
        existing.summary_text = text
        existing.llm_model = provider.llm_model_label
        existing.generated_at = datetime.now(UTC)
        existing.edited = False
        summary = existing
    else:
        summary = ExecutiveSummary(
            exercise_id=exercise_id,
            summary_text=text,
            llm_model=provider.llm_model_label,
        )
    session.add(summary)
    try:
        await session.flush()
        assert summary.id is not None
        # Inside the transaction: the IntegrityError branch below rolls back, which
        # discards the buffered event — the loser must not broadcast a frame for a
        # row it never created (same discipline as the assess path).
        record(
            session,
            SummaryGenerated(exercise_id=exercise_id, summary_id=summary.id),
        )
        await session.commit()
    except IntegrityError:
        # Two concurrent drafts raced the exercise_id unique constraint (#269). First
        # draft wins: hand back the winner's row instead of dying in the logs.
        await session.rollback()
        winner = (
            await session.exec(
                select(ExecutiveSummary).where(
                    ExecutiveSummary.exercise_id == exercise_id
                )
            )
        ).one_or_none()
        if winner is not None:
            return winner
        raise
    await session.refresh(summary)
    await dispatch(session)
    return summary


async def queue_summary_pipeline(session: AsyncSession, exercise_id: int) -> bool:
    """Queue one summary draft per exercise; return whether a job was created.

    Without this, a double-click on "draft summary" fired two paid provider calls
    racing each other into the unique constraint (#269) — same guard shape as
    ``queue_llm_pipeline``, and since #213 it holds across replicas rather than
    within one process.
    """
    from app.services import task_queue
    from app.services.report_service import executive_summary_for_exercise

    revision = _summary_revision(await executive_summary_for_exercise(session, exercise_id))
    args: dict[str, int | str] = {"exercise_id": exercise_id}
    if revision is not None:
        args["requested_revision"] = revision
    return await task_queue.defer_job_once(
        session,
        task_queue.TASK_GENERATE_SUMMARY,
        queueing_lock=f"summary:{exercise_id}",
        args=args,
    )


async def run_summary_pipeline(exercise_id: int, *, requested_revision: str | None = None) -> None:
    """Background task (#113): draft the after-action executive summary."""
    try:
        return await _run_summary_pipeline(exercise_id, requested_revision=requested_revision)
    except Exception:
        failure = RuntimeError("LLM summary pipeline failed")
    # Raise outside the handler so the queue cannot log the original exception chain.
    raise failure


async def _run_summary_pipeline(exercise_id: int, *, requested_revision: str | None = None) -> None:
    if active_provider() is None:
        logger.info("Summary pipeline skipped: no AI provider configured (LLM_PROVIDER)")
        return

    from app.models.exercise import Exercise

    async with AsyncSession(engine, expire_on_commit=False) as session:
        exercise = await session.get(Exercise, exercise_id)
        # Gate on the exercise's own AI opt-in too, matching the assessment path.
        if not exercise or not exercise.llm_enabled:
            return
        await generate_executive_summary(
            session, exercise_id, worker_owned=True, requested_revision=requested_revision
        )


def summary_payload(s) -> dict:
    return ExecutiveSummaryPublic.from_model(s).model_dump(mode="json")


def assessment_payload(a) -> dict:
    return AssessmentPublic(
        id=a.id,
        response_id=a.response_id,
        llm_model=a.llm_model,
        assessment_text=a.assessment_text,
        decision_quality=a.decision_quality,
        recommended_branch_option_id=a.recommended_branch_option_id,
        assessed_at=a.assessed_at.isoformat(),
    ).model_dump(mode="json")


def suggested_payload(s) -> dict:
    return SuggestedInjectPublic(
        id=s.id,
        exercise_id=s.exercise_id,
        triggered_by_response_id=s.triggered_by_response_id,
        title=s.title,
        content=s.content,
        target_teams=s.target_teams,
        llm_model=s.llm_model,
        status=s.status,
        reviewed_by=s.reviewed_by,
        reviewed_at=s.reviewed_at.isoformat() if s.reviewed_at else None,
        generated_at=s.generated_at.isoformat(),
    ).model_dump(mode="json")
