"""Draft schedules use local wall time, UTC instants and half-open conflict windows."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseMember, ExerciseState
from app.models.preparation import ExercisePlan
from app.models.user import User, UserRole
from app.services import plan_service

PLAN = {
    "revision": 0,
    "local_start": "2026-04-05T02:30",
    "timezone": "Australia/Sydney",
    "fold": 1,
    "duration_minutes": 90,
    "reminder_minutes": None,
    "required_checks": ["timing"],
}


@pytest.mark.parametrize(
    ("local", "zone", "fold", "expected"),
    [
        ("2026-04-05T02:30", "Australia/Sydney", 0, datetime(2026, 4, 4, 15, 30, tzinfo=UTC)),
        ("2026-04-05T02:30", "Australia/Sydney", 1, datetime(2026, 4, 4, 16, 30, tzinfo=UTC)),
        ("2026-10-04T03:15", "Australia/Adelaide", None, datetime(2026, 10, 3, 16, 45, tzinfo=UTC)),
        ("2026-11-01T01:30", "America/New_York", 1, datetime(2026, 11, 1, 6, 30, tzinfo=UTC)),
    ],
)
def test_resolve_start(local, zone, fold, expected):
    instant = plan_service.resolve_start(local, zone, fold)
    assert instant == expected
    assert instant.utcoffset() == timedelta(0)


async def test_schedule_round_trip_stale_edit_and_clear(
    client: AsyncClient, facilitator_token: str, draft_exercise: Exercise
):
    url = f"/api/exercises/{draft_exercise.id}/preparation"
    headers = {"Authorization": f"Bearer {facilitator_token}"}

    async def read():
        response = await client.get(url, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()["plan"]

    initial = await read()
    assert initial["revision"] == 0 and initial["starts_at"] is None
    for revision in (0, 1):
        response = await client.put(
            f"{url}/plan", headers=headers, json=PLAN | {"revision": revision}
        )
        assert response.status_code == 200, response.text
        assert response.json() == {"revision": 1}

    stored = await read()
    instant = datetime.fromisoformat(stored.pop("starts_at"))
    assert instant == datetime(2026, 4, 4, 16, 30, tzinfo=UTC)
    assert stored == PLAN | {"revision": 1}
    clear = PLAN | {"local_start": None, "fold": None}
    stale = await client.put(f"{url}/plan", headers=headers, json=clear)
    assert stale.status_code == 409
    assert (await read())["local_start"] == PLAN["local_start"]

    cleared = await client.put(f"{url}/plan", headers=headers, json=clear | {"revision": 1})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json() == {"revision": 2}
    plan = await read()
    assert plan["revision"] == 2
    assert plan["local_start"] is plan["starts_at"] is plan["fold"] is None


async def test_invalid_schedule_does_not_write_a_plan(
    client: AsyncClient, facilitator_token: str, draft_exercise: Exercise
):
    url = f"/api/exercises/{draft_exercise.id}/preparation"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    for change, reason in [
        ({"local_start": "2026-10-04T02:30"}, "does not exist"),
        ({"local_start": "2026-03-08T02:30", "timezone": "America/New_York"}, "does not exist"),
        ({"local_start": "2026-04-05T02:30"}, "ambiguous"),
        ({"timezone": "Australia/Nowhere"}, "timezone"),
        ({"timezone": "localtime"}, "timezone"),
        ({"timezone": "posixrules"}, "timezone"),
        ({"timezone": "posix/Australia/Sydney"}, "timezone"),
        ({"timezone": "right/UTC", "local_start": None}, "timezone"),
        ({"local_start": "2026-04-05 02:30"}, None),
        ({"local_start": "2026-02-30T12:00"}, None),
        ({"local_start": None, "reminder_minutes": 15}, "reminder"),
        ({"duration_minutes": 0}, None),
        ({"duration_minutes": 1441}, None),
    ]:
        body = PLAN | {"local_start": "2026-05-01T10:00", "fold": None} | change
        response = await client.put(f"{url}/plan", headers=headers, json=body)
        assert response.status_code == 422, (change, response.text)
        if reason:
            assert reason in response.text.lower()
    assert (await client.get(url, headers=headers)).json()["plan"]["revision"] == 0


async def test_past_schedule_warns_without_blocking_save(
    client: AsyncClient, facilitator_token: str, draft_exercise: Exercise
):
    url = f"/api/exercises/{draft_exercise.id}/preparation"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    body = PLAN | {"local_start": "2001-01-01T10:00", "fold": None, "required_checks": []}
    response = await client.put(f"{url}/plan", headers=headers, json=body)
    assert response.status_code == 200, response.text
    data = (await client.get(url, headers=headers)).json()
    timing = next(check for check in data["checks"] if check["code"] == "timing")
    assert not timing["passed"] and not timing["required"]
    assert data["plan"]["local_start"] == body["local_start"]


async def _schedule(session, exercise, start, minutes=60):
    session.add(exercise)
    await session.flush()
    plan = ExercisePlan(
        exercise_id=exercise.id,
        starts_at=start,
        duration_minutes=minutes,
        updated_by=exercise.created_by,
    )
    session.add(plan)
    await session.flush()
    return plan


async def test_creator_conflicts_only_include_overlapping_other_drafts(
    session: AsyncSession, draft_exercise: Exercise
):
    start = datetime(2030, 1, 2, tzinfo=UTC)
    plan = await _schedule(session, draft_exercise, start)
    cases = [(-90, 90, 0), (60, 30, 0), (-89, 90, 1), (59, 5, 2), (5, 10, 3)]
    for offset, duration, count in cases:
        other = Exercise(
            title=f"Draft {offset}",
            scenario_id=draft_exercise.scenario_id,
            created_by=draft_exercise.created_by,
        )
        await _schedule(session, other, start + timedelta(minutes=offset), duration)
        assert await plan_service.conflicts(session, draft_exercise, plan) == count
    other.state = ExerciseState.completed
    await session.flush()
    assert await plan_service.conflicts(session, draft_exercise, plan) == 2


async def test_other_creator_requires_confirmed_participation_on_both_sides(
    session: AsyncSession, draft_exercise: Exercise, second_facilitator: User, participant: User
):
    start = datetime(2030, 1, 2, tzinfo=UTC)
    plan = await _schedule(session, draft_exercise, start)
    other = Exercise(
        title="Private draft",
        scenario_id=draft_exercise.scenario_id,
        created_by=second_facilitator.id,
    )
    await _schedule(session, other, start)
    members = [
        ExerciseMember(
            exercise_id=exercise.id,
            user_id=participant.id,
            role_at_enrolment=UserRole.participant,
            invitation_state="accepted",
        )
        for exercise in (draft_exercise, other)
    ]
    session.add_all(members)
    await session.flush()
    assert await plan_service.conflicts(session, draft_exercise, plan) == 1
    for member in members:
        member.invitation_state = "pending"
        await session.flush()
        assert await plan_service.conflicts(session, draft_exercise, plan) == 0
        member.invitation_state = "accepted"
        member.role_at_enrolment = UserRole.observer
        await session.flush()
        assert await plan_service.conflicts(session, draft_exercise, plan) == 0
        member.role_at_enrolment = UserRole.participant
