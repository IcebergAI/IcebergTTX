"""Draft readiness is advisory until the owner opts into specific launch checks."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise, ExerciseState, ExerciseStateTransition, SnapshotProvenance
from app.models.preparation import ExercisePlan, PreparationNotice
from app.models.user import User
from app.services.exercise_service import enrol_member


async def _checks(client: AsyncClient, base: str, headers: dict) -> dict:
    response = await client.get(f"{base}/preparation", headers=headers)
    assert response.status_code == 200
    return {check["code"]: check for check in response.json()["checks"]}


async def _require(client: AsyncClient, base: str, headers: dict, *codes: str) -> None:
    response = await client.put(
        f"{base}/preparation/plan",
        headers=headers,
        json={
            "revision": 0,
            "local_start": None,
            "timezone": "UTC",
            "fold": None,
            "duration_minutes": 60,
            "reminder_minutes": None,
            "required_checks": list(codes),
        },
    )
    assert response.status_code == 200
    assert response.json()["revision"] == 1


async def _assert_unstarted(session: AsyncSession, exercise_id: int) -> None:
    stored = await session.get(Exercise, exercise_id, populate_existing=True)
    assert stored is not None and stored.state == ExerciseState.draft
    assert stored.started_at is None and stored.launch_snapshot_digest is None
    assert stored.launch_provenance == SnapshotProvenance.pending
    history = select(ExerciseStateTransition).where(
        ExerciseStateTransition.exercise_id == exercise_id
    )
    assert not (await session.exec(history)).all()


async def test_readiness_is_read_only_and_warnings_allow_quick_start(
    client: AsyncClient, session: AsyncSession, draft_exercise: Exercise, facilitator_token: str
):
    exercise_id = draft_exercise.id
    assert exercise_id is not None
    base = f"/api/exercises/{exercise_id}"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    checks = await _checks(client, base, headers)
    assert set(checks) == {
        "participants",
        "audience",
        "invitations",
        "timing",
        "conflicts",
        "delivery",
    }
    assert not any(check["required"] for check in checks.values())
    for code in ("participants", "audience", "timing", "delivery"):
        assert not checks[code]["passed"] and checks[code]["detail"]
    assert await session.get(ExercisePlan, exercise_id) is None
    notices = select(PreparationNotice).where(PreparationNotice.exercise_id == exercise_id)
    assert not (await session.exec(notices)).all()
    await _assert_unstarted(session, exercise_id)

    started = await client.post(f"{base}/start", headers=headers)
    assert started.status_code == 200
    assert started.json()["state"] == "active"


@pytest.mark.parametrize(("elapsed", "allowed"), [(30, True), (60, False)])
async def test_required_timing_allows_launch_during_slot_but_excludes_end(
    client: AsyncClient,
    session: AsyncSession,
    draft_exercise: Exercise,
    facilitator_token: str,
    elapsed: int,
    allowed: bool,
):
    exercise_id = draft_exercise.id
    assert exercise_id is not None
    base = f"/api/exercises/{exercise_id}"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    start = datetime(2030, 6, 1, 9, tzinfo=UTC)
    session.add(
        ExercisePlan(
            exercise_id=exercise_id,
            starts_at=start,
            duration_minutes=60,
            required_checks=["timing"],
            updated_by=draft_exercise.created_by,
        )
    )
    await session.commit()

    with patch("app.services.preflight_service.datetime") as clock:
        clock.now.return_value = start + timedelta(minutes=elapsed)
        timing = (await _checks(client, base, headers))["timing"]
        assert timing["required"] and timing["passed"] is allowed
        response = await client.post(f"{base}/start", headers=headers)
    if allowed:
        assert response.status_code == 200 and response.json()["state"] == "active"
    else:
        assert response.status_code == 409 and "Timing" in response.json()["detail"]
        await _assert_unstarted(session, exercise_id)


async def test_launch_rechecks_changed_roster_before_snapshot_or_transition(
    client: AsyncClient,
    session: AsyncSession,
    draft_exercise: Exercise,
    facilitator_token: str,
    participant: User,
    count_statements,
):
    exercise_id = draft_exercise.id
    assert exercise_id is not None and participant.id is not None
    base = f"/api/exercises/{exercise_id}"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    await enrol_member(session, exercise=draft_exercise, user_id=participant.id, group_id="it_ops")
    await _require(client, base, headers, "participants")
    with count_statements() as preview_sql:
        check = (await _checks(client, base, headers))["participants"]
    assert not any('FOR SHARE OF "user"' in sql for sql in preview_sql)
    assert check["required"] and check["passed"]

    removed = await client.delete(f"{base}/members/{participant.id}", headers=headers)
    assert removed.status_code == 204
    with patch("app.services.launch_snapshot_service.build_launch_content") as capture:
        with count_statements() as launch_sql:
            blocked = await client.post(f"{base}/start", headers=headers)
        capture.assert_not_awaited()
    assert any('ORDER BY "user".id FOR SHARE OF "user"' in sql for sql in launch_sql)
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert isinstance(detail, str) and "participant" in detail.lower()
    await _assert_unstarted(session, exercise_id)


async def test_invitation_and_rehearsal_gate_first_launch_only(
    client: AsyncClient,
    session: AsyncSession,
    draft_exercise: Exercise,
    facilitator_token: str,
    participant: User,
):
    assert participant.id is not None
    base = f"/api/exercises/{draft_exercise.id}"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    member = await enrol_member(
        session, exercise=draft_exercise, user_id=participant.id, group_id="it_ops"
    )
    # A rejected start can roll back and expire the session's loaded objects.
    user_id, member_id = participant.id, member.id
    await _require(client, base, headers, "participants", "invitations", "delivery")
    checks = await _checks(client, base, headers)
    for code in ("invitations", "delivery"):
        assert checks[code]["required"] and not checks[code]["passed"]
    assert (await client.post(f"{base}/start", headers=headers)).status_code == 409

    accepted = await client.put(
        f"{base}/preparation/members/{user_id}/invitation",
        headers=headers,
        json={
            "member_id": member_id,
            "expected_state": "untracked",
            "invitation_state": "accepted",
        },
    )
    assert accepted.status_code == 200
    assert (await client.post(f"{base}/start", headers=headers)).status_code == 409
    rehearsal = await client.post(f"{base}/preparation/rehearse", headers=headers)
    assert rehearsal.status_code == 200 and rehearsal.json()["outcome"] == "delivered"
    checks = await _checks(client, base, headers)
    assert all(checks[code]["passed"] for code in ("participants", "invitations", "delivery"))
    assert not checks["timing"]["passed"] and not checks["timing"]["required"]
    started = await client.post(f"{base}/start", headers=headers)
    assert started.status_code == 200 and started.json()["launch_snapshot_digest"]

    assert (await client.post(f"{base}/pause", headers=headers)).status_code == 200
    # The only participant is no longer eligible, but this run has already launched.
    participant.is_active = False
    session.add(participant)
    await session.commit()
    resumed = await client.post(f"{base}/resume", headers=headers)
    assert resumed.status_code == 200 and resumed.json()["state"] == "active"
    assert resumed.json()["launch_snapshot_digest"] == started.json()["launch_snapshot_digest"]
