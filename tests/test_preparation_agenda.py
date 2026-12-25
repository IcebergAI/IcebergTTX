"""The agenda belongs to the creator and follows the current draft schedule."""

from datetime import UTC, datetime

from app.models.preparation import ExercisePlan, PreparationNotice
from app.services import exercise_service

AGENDA = "/api/preparation/agenda"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _plan(exercise):
    return ExercisePlan(
        exercise_id=exercise.id,
        updated_by=exercise.created_by,
        revision=2,
        starts_at=datetime(2035, 5, 6, 12, tzinfo=UTC),
        reminder_minutes=15,
    )


async def test_agenda_is_private_and_counts_only_the_current_reminder(
    client,
    session,
    draft_exercise,
    facilitator_token,
    second_facilitator,
    second_facilitator_token,
    participant_token,
):
    await exercise_service.enrol_member(
        session, exercise=draft_exercise, user_id=second_facilitator.id
    )
    eid, creator = draft_exercise.id, draft_exercise.created_by

    def receipt(revision, kind):
        return PreparationNotice(
            exercise_id=eid, recipient_id=creator, revision=revision, kind=kind, outcome="delivered"
        )

    session.add_all([_plan(draft_exercise), receipt(1, "reminder"), receipt(2, "rehearsal")])
    await session.commit()

    async def check_reminder(reminded):
        response = await client.get(AGENDA, headers=_auth(facilitator_token))
        assert response.status_code == 200
        assert response.json() == [
            {
                "exercise_id": eid,
                "starts_at": "2035-05-06T12:00:00Z",
                "timezone": "UTC",
                "reminded": reminded,
            }
        ]

    await check_reminder(False)
    session.add(receipt(2, "reminder"))
    await session.commit()
    await check_reminder(True)

    other = await client.get(AGENDA, headers=_auth(second_facilitator_token))
    assert other.status_code == 200
    assert other.json() == []
    denied = await client.get(AGENDA, headers=_auth(participant_token))
    assert denied.status_code == 403


async def test_agenda_omits_active_exercises_and_cleared_schedules(
    client, session, draft_exercise, active_exercise, facilitator_token
):
    session.add_all([_plan(draft_exercise), _plan(active_exercise)])
    await session.commit()
    headers = _auth(facilitator_token)
    before = await client.get(AGENDA, headers=headers)
    assert before.status_code == 200
    assert [item["exercise_id"] for item in before.json()] == [draft_exercise.id]

    cleared = await client.put(
        f"/api/exercises/{draft_exercise.id}/preparation/plan",
        headers=headers,
        json={
            "revision": 2,
            "local_start": None,
            "timezone": "UTC",
            "duration_minutes": 60,
            "required_checks": [],
        },
    )
    assert cleared.status_code == 200
    after = await client.get(AGENDA, headers=headers)
    assert after.status_code == 200
    assert after.json() == []
