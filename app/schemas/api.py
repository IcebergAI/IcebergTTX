"""Pydantic response models for the JSON API.

These mirror the dict shapes built by the routers' ``_out``/payload helpers.
Declaring them as ``response_model`` lets FastAPI filter (drop unexpected/secret
fields), document (OpenAPI), and serialise responses via Pydantic. Fields that
some routes omit (e.g. an inject's ``options`` is only resolved when a session is
available) are optional so the same model serves every variant. Timestamp fields
are strings because the helpers emit ``.isoformat()``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.models.communication import CommDirection
from app.models.exercise import ExerciseState, SnapshotProvenance
from app.models.inject import InjectState
from app.models.suggested_inject import SuggestedInjectStatus
from app.models.user import UserRole
from app.scenario_time import ScenarioMinutes

if TYPE_CHECKING:
    from app.models.exercise import Exercise, ExerciseMember
    from app.models.report_summary import ExecutiveSummary


class UserPublic(BaseModel):
    id: int
    email: str
    display_name: str
    role: UserRole
    team: str | None = None
    is_active: bool
    is_admin: bool = False
    must_change_password: bool = False


class ExercisePublic(BaseModel):
    id: int
    scenario_id: int
    title: str
    # Denormalised for list views (the dashboard renders it beside the exercise title).
    # Only the list route populates it; single-exercise routes leave it None.
    scenario_title: str | None = None
    state: ExerciseState
    current_node_id: str | None = None
    llm_enabled: bool
    launch_provenance: SnapshotProvenance
    launch_snapshot_digest: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    # Pause-aware clock (#116) — the client ticks HH:MM:SS from these without per-second WS.
    paused_at: str | None = None
    accumulated_pause_seconds: float = 0.0
    created_by: int
    created_at: str

    @classmethod
    def from_model(cls, ex: Exercise, scenario_title: str | None = None) -> ExercisePublic:
        assert ex.id is not None
        return cls(
            id=ex.id,
            scenario_id=ex.scenario_id,
            title=ex.title,
            scenario_title=scenario_title,
            state=ex.state,
            current_node_id=ex.current_node_id,
            llm_enabled=ex.llm_enabled,
            launch_provenance=ex.launch_provenance,
            launch_snapshot_digest=ex.launch_snapshot_digest,
            started_at=ex.started_at.isoformat() if ex.started_at else None,
            ended_at=ex.ended_at.isoformat() if ex.ended_at else None,
            paused_at=ex.paused_at.isoformat() if ex.paused_at else None,
            accumulated_pause_seconds=ex.accumulated_pause_seconds,
            created_by=ex.created_by,
            created_at=ex.created_at.isoformat(),
        )


class LaunchSnapshotPublic(BaseModel):
    digest: str
    schema_version: str
    content: dict[str, Any]
    created_at: str


class ExerciseStateChange(BaseModel):
    """Canonical post-commit WebSocket payload for a lifecycle transition (#129)."""

    transition_id: int
    exercise_id: int
    previous_state: ExerciseState
    new_state: ExerciseState
    # Compatibility alias for clients written against the original envelope.
    state: ExerciseState
    actor_id: int | None = None
    transitioned_at: str
    started_at: str | None = None
    ended_at: str | None = None
    paused_at: str | None = None
    accumulated_pause_seconds: float = 0.0


class ExerciseProgressCursorPublic(BaseModel):
    group_id: str | None = None
    current_node_id: str | None = None
    current_inject_id: int | None = None
    advanced_at: str
    advanced_by: int | None = None


class InjectResolutionPublic(BaseModel):
    inject_id: int
    group_id: str | None = None
    state: InjectState
    resolved_at: str | None = None
    resolved_by: int | None = None
    resolution_reason: str | None = None


class ExerciseProgressionPublic(BaseModel):
    exercise_id: int
    cursors: list[ExerciseProgressCursorPublic]
    resolutions: list[InjectResolutionPublic]


class ExecutiveSummaryPublic(BaseModel):
    """LLM-drafted (and facilitator-editable) executive summary for the report (#113)."""

    exercise_id: int
    summary_text: str
    llm_model: str
    edited: bool
    generated_at: str

    @classmethod
    def from_model(cls, summary: ExecutiveSummary) -> ExecutiveSummaryPublic:
        return cls(
            exercise_id=summary.exercise_id,
            summary_text=summary.summary_text,
            llm_model=summary.llm_model,
            edited=summary.edited,
            generated_at=summary.generated_at.isoformat(),
        )


class ReportSummaryState(BaseModel):
    """Executive-summary state for the review UI: whether AI drafting is available
    (a provider is configured AND the exercise opted in) plus the current summary."""

    available: bool
    summary: ExecutiveSummaryPublic | None = None


class DebriefNotes(BaseModel):
    """Owner-only debrief payload (#112): the scenario author's read-only talking
    points alongside the editable exercise-level notes. Never returned by the
    participant-visible exercise routes."""

    exercise_id: int
    scenario_debrief_notes: str | None = None  # read-only, from the scenario definition
    debrief_notes: str | None = None  # editable, facilitator's observations


class MemberPublic(BaseModel):
    id: int
    exercise_id: int
    user_id: int
    group_id: str | None = None
    role_at_enrolment: UserRole
    joined_at: str

    @classmethod
    def from_model(cls, m: ExerciseMember) -> MemberPublic:
        assert m.id is not None
        return cls(
            id=m.id,
            exercise_id=m.exercise_id,
            user_id=m.user_id,
            group_id=m.group_id,
            role_at_enrolment=m.role_at_enrolment,
            joined_at=m.joined_at.isoformat(),
        )


class ScenarioSummary(BaseModel):
    id: int
    title: str
    description: str | None = None
    version: str
    tags: list[str]
    inject_count: int
    branch_count: int
    created_by: int
    created_at: str
    updated_at: str


class ScenarioDetail(ScenarioSummary):
    definition: dict[str, Any]


class InjectPublic(BaseModel):
    id: int
    exercise_id: int
    scenario_node_id: str | None = None
    title: str
    content: str
    target_teams: list[str] | None = None
    group_id: str | None = None
    sequence_order: int
    state: InjectState
    released_at: str | None = None
    released_by: int | None = None
    resolved_at: str | None = None
    resolved_by: int | None = None
    resolution_reason: str | None = None
    # Scheduled release offset in minutes from exercise start (#116); None = manual-only.
    release_offset_minutes: int | None = None
    scenario_time_offset_minutes: ScenarioMinutes | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # Facilitators distinguish launch configuration from runtime additions.
    created_during_run: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    attachment: dict[str, Any] | None = None
    # Present only when the scenario node is resolved (a session was available).
    options: list[dict[str, Any]] | None = None
    next_inject_id: str | None = None
    free_text_response: bool | None = None


class ResponsePublic(BaseModel):
    id: int
    inject_id: int
    exercise_id: int
    user_id: int
    group_id: str | None = None
    content: str
    selected_option: str | None = None
    submitted_at: str
    assessment_id: int | None = None
    # Facilitator view only.
    next_injects: list[dict[str, Any]] | None = None
    next_inject_ids: list[str] | None = None
    progression: ExerciseProgressionPublic | None = None


class CommunicationPublic(BaseModel):
    id: int
    exercise_id: int
    sender_id: int | None = None
    sender_team: str | None = None
    direction: CommDirection
    external_entity: str | None = None
    subject: str
    body: str
    triggered_by_inject_id: int | None = None
    visible_to_teams: list[str] | None = None
    sent_at: str
    is_read: bool = False
    read_at: str | None = None


class InjectCommentPublic(BaseModel):
    id: int
    inject_id: int
    exercise_id: int
    user_id: int
    author_name: str
    group_id: str | None = None
    content: str
    created_at: str


class AssessmentPublic(BaseModel):
    id: int
    response_id: int
    llm_model: str
    assessment_text: str
    decision_quality: str | None = None
    recommended_branch_option_id: str | None = None
    assessed_at: str


class TimelineEvent(BaseModel):
    """One event in the merged exercise timeline (#111).

    A flat model where each ``kind`` populates a different subset of the optional
    payload fields (same "one model, optional fields" convention as the *Public
    schemas above). ``at`` is an ISO timestamp string.
    """

    kind: (
        str  # inject_released | inject_resolved | response | communication | comment | state_change
    )
    at: str
    scenario_time_offset_minutes: ScenarioMinutes | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    # inject_released
    inject_id: int | None = None
    scenario_node_id: str | None = None
    title: str | None = None
    target_teams: list[str] | None = None
    released_by: int | None = None
    resolved_by: int | None = None
    resolution_reason: str | None = None
    # response
    response_id: int | None = None
    selected_option: str | None = None
    decision_quality: str | None = None
    # communication
    communication_id: int | None = None
    direction: CommDirection | None = None
    external_entity: str | None = None
    subject: str | None = None
    sender_id: int | None = None
    sender_team: str | None = None
    visible_to_teams: list[str] | None = None
    triggered_by_inject_id: int | None = None
    # comment
    comment_id: int | None = None
    # response + comment
    user_id: int | None = None
    group_id: str | None = None
    content: str | None = None
    # state_change
    transition_id: int | None = None
    action: str | None = None
    actor_id: int | None = None
    previous_state: ExerciseState | None = None
    new_state: ExerciseState | None = None


class SuggestedInjectPublic(BaseModel):
    id: int
    exercise_id: int
    triggered_by_response_id: int
    title: str
    content: str
    target_teams: list[str] | None = None
    llm_model: str
    status: SuggestedInjectStatus
    reviewed_by: int | None = None
    reviewed_at: str | None = None
    generated_at: str


class SubmitResponseRequest(BaseModel):
    """A participant's answer to an inject.

    Here rather than in the router because it crosses a module boundary — the response
    -requirements tests validate against it directly, and a router is not an import
    target. See the schema-placement rule in CLAUDE.md.
    """

    inject_id: int
    content: str = ""
    selected_option: str | None = None


class UnreadCount(BaseModel):
    unread: int
