"""Runtime scenario labels use a separate edit path from release scheduling (#328)."""

from unittest.mock import AsyncMock

import pytest

from app.routers import injects
from app.services.ws_manager import manager

MINUTES = "scenario_time_offset_minutes"
BRIEF = {"title": "Call received", "content": "Prepare an update."}


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def owner(facilitator_token):
    return _headers(facilitator_token)


@pytest.fixture
def path(active_exercise):
    return f"/api/exercises/{active_exercise.id}/injects"


async def test_runtime_time_edit_and_explicit_clear(
    client, owner, path, active_exercise, monkeypatch
):
    arm = AsyncMock()
    notify = AsyncMock()
    monkeypatch.setattr(injects, "arm_inject_schedule", arm)
    monkeypatch.setattr(manager, "send_to_facilitators", notify)
    created = await client.post(path, headers=owner, json={**BRIEF, MINUTES: -2880})
    assert created.status_code == 201
    row = created.json()
    assert row[MINUTES] == -2880 and row["created_during_run"] is True
    url = f"{path}/{row['id']}"
    for minutes in (0, 185, None):
        response = await client.patch(
            f"{url}/scenario-time", headers=owner, json={MINUTES: minutes}
        )
        assert response.status_code == 200
        assert response.json().get(MINUTES) == minutes
        assert response.json()["release_offset_minutes"] is None
        notify.assert_awaited_once()
        exercise_id, event = notify.await_args.args
        assert exercise_id == active_exercise.id and event["type"] == "inject_updated"
        assert event["payload"]["id"] == row["id"]
        assert event["payload"].get(MINUTES) == minutes
        notify.reset_mock()
    assert (await client.get(url, headers=owner)).json().get(MINUTES) is None
    arm.assert_not_awaited()


async def test_runtime_time_strict_json_and_missing_patch_field(client, owner, path):
    created = await client.post(path, headers=owner, json={**BRIEF, MINUTES: 2_147_483_647})
    assert created.status_code == 201
    url = f"{path}/{created.json()['id']}"
    patch = f"{url}/scenario-time"
    for value in (True, 1.0, "30", -2_147_483_648, 2_147_483_648):
        invalid = {MINUTES: value}
        rejected = await client.post(path, headers=owner, json={**BRIEF, **invalid})
        assert rejected.status_code == 422
        assert (await client.patch(patch, headers=owner, json=invalid)).status_code == 422
    for invalid in ({}, {MINUTES: None, "release_offset_minutes": 0}):
        assert (await client.patch(patch, headers=owner, json=invalid)).status_code == 422
    assert (await client.get(url, headers=owner)).json()[MINUTES] == 2_147_483_647


async def test_multipart_signed_scenario_minutes(client, owner, path, monkeypatch, tmp_path):
    monkeypatch.setattr(injects, "ATTACHMENT_ROOT", tmp_path)
    files = {"attachment": ("brief.txt", b"Update", "text/plain")}
    for bad in ("1.0", "1_0", "true", "-2147483648"):
        response = await client.post(path, headers=owner, data={**BRIEF, MINUTES: bad}, files=files)
        assert response.status_code == 422
    assert not list(tmp_path.iterdir())
    for raw, expected in (("-2147483647", -2_147_483_647), ("0", 0), ("", None)):
        response = await client.post(path, headers=owner, data={**BRIEF, MINUTES: raw}, files=files)
        assert response.status_code == 201
        assert response.json().get(MINUTES) == expected
        assert response.json()["attachment"]["filename"] == "brief.txt"


async def test_only_pending_runtime_injects_are_editable(
    client, path, owner, draft_exercise, second_facilitator_token, participant_token
):
    change = {MINUTES: 45}
    draft = f"/api/exercises/{draft_exercise.id}/injects"
    for collection in (draft, path):
        seeded = (await client.get(collection, headers=owner)).json()[0]
        frozen = f"{collection}/{seeded['id']}/scenario-time"
        assert (await client.patch(frozen, headers=owner, json=change)).status_code == 409

    created = await client.post(path, headers=owner, json=BRIEF)
    inject_id = created.json()["id"]
    patch = f"{path}/{inject_id}/scenario-time"
    for token in (participant_token, second_facilitator_token):
        assert (await client.patch(patch, headers=_headers(token), json=change)).status_code == 403
    wrong = f"{draft}/{inject_id}/scenario-time"
    assert (await client.patch(wrong, headers=owner, json=change)).status_code == 404
    assert (await client.post(f"{path}/{inject_id}/release", headers=owner)).status_code == 200
    assert (await client.patch(patch, headers=owner, json=change)).status_code == 409


async def test_completed_exercise_keeps_pending_runtime_time(client, owner, path, active_exercise):
    created = await client.post(path, headers=owner, json={**BRIEF, MINUTES: -10})
    url = f"{path}/{created.json()['id']}"
    complete = await client.post(f"/api/exercises/{active_exercise.id}/complete", headers=owner)
    assert complete.status_code == 200
    rejected = await client.patch(f"{url}/scenario-time", headers=owner, json={MINUTES: None})
    assert rejected.status_code == 409
    assert (await client.get(url, headers=owner)).json()[MINUTES] == -10
