"""Read-only draft checks shared by preparation and opt-in launch policy."""

from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter
from sqlalchemy.orm import InstrumentedAttribute, load_only
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember
from app.models.inject import Inject, InjectState
from app.models.preparation import ExercisePlan
from app.models.user import User, UserRole
from app.schemas.preparation import Check, CheckCode, Invitation, MemberRead
from app.services import notice_service, plan_service
from app.services.progression_service import inject_audience_contexts

_invitation: TypeAdapter[Invitation] = TypeAdapter(Invitation)


async def members(session: AsyncSession, exercise_id: int) -> list[MemberRead]:
    rows = await session.exec(
        select(ExerciseMember, User.display_name, User.is_active)
        .join(User, col(User.id) == ExerciseMember.user_id)
        .where(ExerciseMember.exercise_id == exercise_id)
        .order_by(User.display_name, col(ExerciseMember.id))
    )
    result: list[MemberRead] = []
    for member, name, active in rows:
        assert member.id is not None
        result.append(
            MemberRead(
                member_id=member.id,
                user_id=member.user_id,
                name=name,
                role=member.role_at_enrolment,
                group_id=member.group_id,
                active=active,
                invitation_state=_invitation.validate_python(member.invitation_state),
            )
        )
    return result


def _attribute(column: object) -> InstrumentedAttribute:
    # load_only needs a mapped attribute, a narrower type than SQLModel's col().
    if not isinstance(column, InstrumentedAttribute):
        raise TypeError("Expected a mapped inject attribute")
    return column


async def _audience(
    session: AsyncSession, exercise: Exercise, participants: list[ExerciseMember]
) -> tuple[bool, str]:
    if not participants:
        return False, "Enrol active participants to receive the injects."
    # Use actual draft rows, including manual additions and each seeded team copy.
    query = (
        select(Inject)
        .where(Inject.exercise_id == exercise.id, Inject.state == InjectState.pending)
        .options(
            load_only(
                _attribute(Inject.group_id),
                _attribute(Inject.target_teams),
                _attribute(Inject.scenario_node_id),
            )
        )
    )
    injects = (await session.exec(query)).all()
    if not injects:
        return False, "Add at least one inject."
    if exercise.current_node_id and not any(
        inject.scenario_node_id == exercise.current_node_id for inject in injects
    ):
        return False, "The starting inject is missing. Review the draft scenario."
    # Only one participant per distinct context is needed for the release check.
    groups = {member.group_id: member for member in participants}
    missing = sum(not inject_audience_contexts(inject, groups.values()) for inject in injects)
    if missing:
        count = "One inject has" if missing == 1 else f"{missing} injects have"
        return False, f"{count} no audience. Check team assignments."
    return True, "All pending injects have an eligible audience."


async def checks(
    session: AsyncSession,
    exercise: Exercise,
    actor_id: int,
    plan: ExercisePlan | None,
    *,
    launching: bool = False,
) -> list[Check]:
    assert exercise.id is not None
    required = set(plan.required_checks) if plan else set()

    def check(code: CheckCode, label: str, passed: bool, detail: str) -> Check:
        return Check(
            code=code, label=label, passed=passed, detail=detail, required=code in required
        )

    query = (
        select(ExerciseMember, User.role, User.is_active)
        .join(User, col(User.id) == ExerciseMember.user_id)
        .where(
            ExerciseMember.exercise_id == exercise.id,
            ExerciseMember.role_at_enrolment == UserRole.participant,
        )
    )
    if launching and required.intersection({"participants", "audience"}):
        # The exercise lock protects membership. Keep current roles and active
        # flags stable until launch commits, taking shared user locks in ID order.
        query = query.order_by(col(User.id)).with_for_update(read=True, of=User)
    rows = (await session.exec(query)).all()
    eligible = [member for member, role, active in rows if active and role == UserRole.participant]
    accepted = sum(member.invitation_state == "accepted" for member, _, _ in rows)
    invited = bool(rows) and accepted == len(rows)
    invitations = "Enrol participants before confirming invitations."
    if rows:
        invitations = f"{accepted} of {len(rows)} participants accepted."
        if not invited:
            invitations += " Confirm the remaining invitations."
    audience, audience_detail = await _audience(session, exercise, eligible)

    timing = False
    timing_detail = "Set a planned start time."
    overlaps = None
    conflict_detail = "Set a start time to check for overlaps."
    if plan and plan.starts_at is not None:
        timing = datetime.now(UTC) < plan.starts_at + timedelta(minutes=plan.duration_minutes)
        timing_detail = (
            "The planned run is upcoming or in progress."
            if timing
            else ("The planned run has ended. Update the start time or duration.")
        )
        overlaps = await plan_service.conflicts(session, exercise, plan)
        conflict_detail = "No overlapping drafts."
        if overlaps:
            count = "one other draft" if overlaps == 1 else f"{overlaps} other drafts"
            conflict_detail = f"This slot overlaps {count}. Review the schedule."
    revision = plan.revision if plan else 0
    notices = await notice_service.recent(session, exercise.id, actor_id, revision)
    delivered = any(n.kind == "rehearsal" and n.outcome == "delivered" for n in notices)

    people = "Enrol an active participant."
    if eligible:
        people = f"{len(eligible)} active participant{'s' if len(eligible) != 1 else ''}."
    return [
        check("participants", "Participants", bool(eligible), people),
        check("audience", "Inject audiences", audience, audience_detail),
        check("invitations", "Invitations", invited, invitations),
        check("timing", "Timing", timing, timing_detail),
        check("conflicts", "Schedule conflicts", overlaps == 0, conflict_detail),
        check(
            "delivery",
            "Delivery rehearsal",
            delivered,
            "Your in-app rehearsal succeeded for this plan."
            if delivered
            else "Rehearse in-app delivery for this plan.",
        ),
    ]
