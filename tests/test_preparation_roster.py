"""Draft roster reuse and invitation tracking (#314)."""

import pytest
from sqlmodel import col, select

from app.models.exercise import ExerciseState
from app.models.user import User, UserRole
from app.services.exercise_service import (
    enrol_member,
    list_members,
    remove_member,
    transition_state,
)


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _choice(user, group=None):
    return {"user_id": user.id, "role": user.role, "group_id": group}


@pytest.fixture
def owner(facilitator_token):
    return _auth(facilitator_token)


@pytest.fixture
def prep(draft_exercise):
    return f"/api/exercises/{draft_exercise.id}/preparation"


@pytest.fixture
async def observer(session, active_exercise):
    user = User(email="observer@example.test", display_name="Former participant")
    session.add(user)
    await session.flush()
    await enrol_member(session, exercise=active_exercise, user_id=user.id, group_id="legal")
    user.role = UserRole.observer
    await session.commit()
    return user


@pytest.fixture
async def source(session, active_exercise, observer):
    return await transition_state(session, active_exercise, ExerciseState.completed)


async def test_preview_and_explicit_confirmation(
    client, session, owner, prep, source, participant, observer, draft_exercise
):
    url = f"{prep}/roster/{source.id}"
    accounts = select(User.id, User.role, User.team, User.is_active).order_by(col(User.id))
    before = (await session.exec(accounts)).all()
    overview = (await client.get(prep, headers=owner)).json()
    assert overview["sources"] == [{"id": source.id, "title": source.title}]
    preview = (await client.get(url, headers=owner)).json()
    assert len(preview) == 2
    candidates = {row["user_id"]: row for row in preview}
    assert candidates[observer.id] == {
        "user_id": observer.id,
        "name": observer.display_name,
        "prior_role": "participant",
        "role": "observer",
        "prior_group_id": "legal",
        "already_enrolled": False,
    }
    assert candidates[participant.id]["prior_group_id"] == participant.team == "it_ops"
    for choices in (
        [],
        [{"user_id": participant.id, "role": "participant"}],
        [{"user_id": participant.id, "group_id": None}],
        [_choice(participant), _choice(participant)],
    ):
        result = await client.post(url, headers=owner, json={"members": choices})
        assert result.status_code == 422
    assert not await list_members(session, draft_exercise.id)

    body = {"members": [_choice(participant)]}
    assert (await client.post(url, headers=owner, json=body)).json() == {"added": 1}
    assert (await client.post(url, headers=owner, json=body)).json() == {"added": 0}
    [member] = await list_members(session, draft_exercise.id)
    assert member.user_id == participant.id
    assert member.group_id is None
    assert member.invitation_state == "untracked"
    preview = (await client.get(url, headers=owner)).json()
    assert {row["user_id"] for row in preview if row["already_enrolled"]} == {participant.id}

    body = {"members": [_choice(participant, "legal")]}
    assert (await client.post(url, headers=owner, json=body)).status_code == 409
    body = {"members": [_choice(observer, "it_ops")]}
    assert (await client.post(url, headers=owner, json=body)).json() == {"added": 1}
    members = await list_members(session, draft_exercise.id)
    assert {m.user_id: (m.role_at_enrolment, m.group_id) for m in members} == {
        participant.id: ("participant", None),
        observer.id: ("observer", "it_ops"),
    }
    assert (await session.exec(accounts)).all() == before


@pytest.mark.parametrize("change", ["role", "inactive", "admin", "facilitator", "team"])
async def test_confirmation_revalidates_entire_selection(
    client, session, owner, prep, source, participant, observer, draft_exercise, change
):
    url = f"{prep}/roster/{source.id}"
    assert len((await client.get(url, headers=owner)).json()) == 2
    choices = [_choice(participant), _choice(observer, "legal")]
    if change == "team":
        choices[1]["group_id"] = "undefined"
    elif change == "inactive":
        observer.is_active = False
    elif change == "admin":
        observer.is_admin = True
    else:
        observer.role = UserRole.facilitator if change == "facilitator" else UserRole.participant
    await session.commit()
    result = await client.post(url, headers=owner, json={"members": choices})
    assert result.status_code == (422 if change == "team" else 409)
    assert not await list_members(session, draft_exercise.id)
    if change in {"inactive", "admin", "facilitator"}:
        preview = (await client.get(url, headers=owner)).json()
        assert [row["user_id"] for row in preview] == [participant.id]


async def test_roster_requires_ownership_of_both_exercises(
    client, session, owner, prep, source, participant, second_facilitator, second_facilitator_token
):
    url = f"{prep}/roster/{source.id}"
    assert (await client.get(url, headers=owner)).status_code == 200
    # Even a successful preview must not grant lasting access to the source.
    source.created_by = second_facilitator.id
    await session.commit()
    assert (await client.get(prep, headers=owner)).json()["sources"] == []
    for headers in (owner, _auth(second_facilitator_token)):
        assert (await client.get(url, headers=headers)).status_code == 403
        result = await client.post(url, headers=headers, json={"members": [_choice(participant)]})
        assert result.status_code == 403


async def test_roster_requires_completed_source_and_draft_target(
    client, session, owner, prep, active_exercise, draft_exercise, participant, second_facilitator
):
    url = f"{prep}/roster/{active_exercise.id}"
    body = {"members": [_choice(participant)]}
    assert (await client.get(prep, headers=owner)).json()["sources"] == []
    assert (await client.get(url, headers=owner)).status_code == 409
    assert (await client.post(url, headers=owner, json=body)).status_code == 409
    await enrol_member(session, exercise=active_exercise, user_id=second_facilitator.id)
    await transition_state(session, active_exercise, ExerciseState.completed)
    # A current participant who previously attended as a facilitator is ineligible.
    second_facilitator.role = UserRole.participant
    await session.commit()
    preview = (await client.get(url, headers=owner)).json()
    assert [row["user_id"] for row in preview] == [participant.id]
    ineligible = {"members": [_choice(participant), _choice(second_facilitator)]}
    assert (await client.post(url, headers=owner, json=ineligible)).status_code == 409
    assert not await list_members(session, draft_exercise.id)
    await transition_state(session, draft_exercise, ExerciseState.active)
    assert (await client.get(url, headers=owner)).status_code == 409
    assert (await client.post(url, headers=owner, json=body)).status_code == 409


async def test_invitation_tracks_membership_and_rejects_stale_updates(
    client, session, owner, prep, draft_exercise, participant, participant_token
):
    args = {"exercise": draft_exercise, "user_id": participant.id}
    member = await enrol_member(session, **args)
    url = f"{prep}/members/{participant.id}/invitation"
    body = {"member_id": member.id, "expected_state": "untracked", "invitation_state": "pending"}
    denied = await client.put(url, headers=_auth(participant_token), json=body)
    assert denied.status_code == 403
    pending = await client.put(url, headers=owner, json=body)
    assert pending.json() == {"invitation_state": "pending"}
    body["invitation_state"] = "declined"
    assert (await client.put(url, headers=owner, json=body)).status_code == 409
    body["expected_state"] = "pending"
    assert (await client.put(url, headers=owner, json=body)).status_code == 200
    [tracked] = (await client.get(prep, headers=owner)).json()["members"]
    assert tracked["member_id"] == member.id
    assert tracked["invitation_state"] == "declined"
    assert tracked["group_id"] == "it_ops"

    await remove_member(session, **args)
    replacement = await enrol_member(session, **args)
    body["expected_state"] = "untracked"
    assert (await client.put(url, headers=owner, json=body)).status_code == 409
    await session.refresh(replacement)
    assert replacement.invitation_state == "untracked"
