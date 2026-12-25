"""Narrative offsets survive launch and playback without changing the room clock."""

from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.communication import CommDirection, Communication
from app.services.exercise_service import create_exercise, enrol_member
from app.services.scenario_service import create_scenario

STORY = "scenario_time_offset_minutes"
SCHEDULE = "release_offset_minutes"


async def test_launch_and_replay_keep_story_time_in_real_event_order(
    client: AsyncClient,
    session: AsyncSession,
    facilitator,
    facilitator_token,
    participant,
    participant_token,
    sample_definition,
):
    first, second = sample_definition.injects
    first.target_teams = []
    first.release_at_minutes = 20
    first.scenario_time_offset_minutes = 185
    second.target_teams = ["it_ops", "legal"]
    second.scenario_time_offset_minutes = 0
    scenario = await create_scenario(
        session, definition=sample_definition, created_by=facilitator.id
    )
    exercise = await create_exercise(
        session, scenario_id=scenario.id, title="Compressed day", created_by=facilitator.id
    )
    await enrol_member(session, exercise=exercise, user_id=participant.id, group_id="it_ops")
    owner = {"Authorization": f"Bearer {facilitator_token}"}
    player = {"Authorization": f"Bearer {participant_token}"}
    base = f"/api/exercises/{exercise.id}"
    started = await client.post(f"{base}/start", headers=owner)
    assert started.status_code == 200
    snapshot = (await client.get(f"{base}/launch-snapshot", headers=owner)).json()
    assert snapshot["digest"] == started.json()["launch_snapshot_digest"]
    content = snapshot["content"]
    assert [n[STORY] for n in content["scenario"]["definition"]["injects"]] == [185, 0]
    rows = (await client.get(f"{base}/injects", headers=owner)).json()
    for copies in (content["injects"], rows):
        assert len(copies) == 3
        assert {(i["scenario_node_id"], i["group_id"], i[SCHEDULE], i[STORY]) for i in copies} == {
            (first.id, None, 20, 185),
            (second.id, "it_ops", None, 0),
            (second.id, "legal", None, 0),
        }

    opening = next(i["id"] for i in rows if i["scenario_node_id"] == first.id)
    followup = next(i["id"] for i in rows if i["group_id"] == "it_ops")
    path = f"{base}/injects/{opening}"
    for action in ("pause", "resume"):
        assert (await client.post(f"{base}/{action}", headers=owner)).status_code == 200
        pending = (await client.get(path, headers=owner)).json()
        assert (pending["state"], pending[SCHEDULE], pending[STORY]) == ("pending", 20, 185)

    early = (await client.post(f"{path}/release", headers=owner)).json()
    assert early["released_at"] and (early[SCHEDULE], early[STORY]) == (20, 185)
    assert (await client.get(path, headers=player)).json()[STORY] == 185
    note = await client.post(
        f"{base}/inject-comments", headers=player, json={"inject_id": opening, "content": "Noted"}
    )
    assert note.status_code == 201
    decision = await client.post(
        f"{base}/responses",
        headers=player,
        json={"inject_id": opening, "content": "Isolate", "selected_option": "opt_a"},
    )
    assert decision.status_code == 201
    resolved = (await client.get(path, headers=owner)).json()
    assert (resolved["state"], resolved[STORY]) == ("resolved", 185)
    later = await client.post(f"{base}/injects/{followup}/release", headers=owner)
    assert later.status_code == 200 and later.json()[STORY] == 0

    # A delayed communication inherits its trigger, even after another node was released.
    session.add(
        Communication(
            exercise_id=exercise.id,
            direction=CommDirection.inbound,
            subject="Update",
            body="New information",
            triggered_by_inject_id=opening,
            created_during_run=True,
        )
    )
    await session.commit()
    events = (await client.get(f"{base}/timeline", headers=owner)).json()
    times = [event["at"] for event in events]
    assert times == sorted(times)
    assert [(e["at"], e[STORY]) for e in events if e["kind"] == "inject_released"] == [
        (early["released_at"], 185),
        (later.json()["released_at"], 0),
    ]
    assert {(e["kind"], e.get(STORY)) for e in events if e["kind"] != "inject_released"} == {
        ("state_change", None),
        ("comment", 185),
        ("response", 185),
        ("inject_resolved", 185),
        ("communication", 185),
    }
    assert (await client.get(f"{base}/launch-snapshot", headers=owner)).json() == snapshot


async def test_runtime_story_and_schedule_edits_are_independent(
    client: AsyncClient, facilitator_token, active_exercise
):
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    base = f"/api/exercises/{active_exercise.id}/injects"
    created = await client.post(
        base, headers=headers, json={"title": "Backstory", "content": "Earlier", STORY: -2880}
    )
    assert created.status_code == 201
    assert created.json()[SCHEDULE] is None
    path = f"{base}/{created.json()['id']}"
    for action, patch, expected in (
        ("schedule", {SCHEDULE: 12}, (12, -2880)),
        ("scenario-time", {STORY: 0}, (12, 0)),
        ("schedule", {SCHEDULE: None}, (None, 0)),
    ):
        changed = await client.patch(f"{path}/{action}", headers=headers, json=patch)
        assert changed.status_code == 200, changed.text
        stored = (await client.get(path, headers=headers)).json()
        assert (stored[SCHEDULE], stored[STORY]) == expected
