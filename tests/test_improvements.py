"""Exercise-scoped improvement actions, history and after-action exports (#313)."""

from datetime import UTC, datetime, timedelta

import pytest


@pytest.fixture
def api(client, facilitator_token):
    async def request(method, path, body=None, *, token=facilitator_token, status=200):
        response = await client.request(
            method,
            f"/api/exercises{path}",
            json=body,
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == status, response.text
        return response.text if path.endswith(".md") else response.json()

    return request


@pytest.fixture
def fields(participant):
    return {
        "title": "Practise the escalation call",
        "owner_id": participant.id,
        "due_date": (datetime.now(UTC).date() - timedelta(days=1)).isoformat(),
    }


async def test_debrief_to_retest_preserves_history_and_exports(
    api, fields, active_exercise, draft_exercise, facilitator, admin, admin_token
):
    run, retest = active_exercise.id, draft_exercise.id
    creator, reviewer = facilitator.id, admin.id
    base = f"/{run}/actions"
    await api("POST", f"/{run}/complete")
    assert "## Improvement Actions" not in await api("GET", f"/{run}/report.md")
    await api("PUT", f"/{run}", {"debrief_notes": "Call tree was out of date."})
    created = await api(
        "POST",
        base,
        {
            **fields,
            "source": "debrief",
            "source_excerpt": "Call tree",
            "objective": "  Escalate promptly  ",
        },
        status=201,
    )
    assert created["objective"] == "Escalate promptly"
    assert created["priority"] == "normal"
    assert created["status"] == "identified" and created["overdue"]
    assert created["revision"] == 1 and created["updated_by"] == creator
    path = f"{base}/{created['id']}"
    await api("PUT", f"/{run}", {"debrief_notes": "Revised notes"})
    edit = {**fields, "revision": 1, "status": "in_progress", "blocker": "Awaiting signoff"}
    progress = await api("PUT", path, edit, token=admin_token)
    assert progress["blocker"] == "Awaiting signoff"
    assert progress["revision"] == 2 and progress["overdue"]
    await api("PUT", path, {**edit, "title": "Stale edit"}, status=409)

    close = {**fields, "revision": 2, "status": "closed", "evidence": "Call tree signed off"}
    for invalid in ({"evidence": " "}, {"blocker": "Still blocked"}):
        await api("PUT", path, {**close, **invalid}, status=422)
    closed = await api("PUT", path, close)
    assert closed["status"] == "closed" and not closed["overdue"]
    await api("POST", f"/{retest}/start")
    await api("POST", f"/{retest}/complete")
    validate = {
        **close,
        "revision": 3,
        "status": "validated",
        "retest_exercise_id": retest,
        "retest_outcome": "Escalation took two minutes",
    }
    validated = await api("PUT", path, validate, token=admin_token)
    assert validated["source_excerpt"] == "Call tree"
    assert validated["status"] == "validated" and not validated["overdue"]
    history = await api("GET", f"{path}/history")
    assert [h["actor_id"] for h in history] == [creator, reviewer, creator, reviewer]
    assert [h["revision"] for h in history] == [1, 2, 3, 4]
    for entry, saved in zip(history, (created, progress, closed, validated), strict=True):
        assert entry["actor_name"]
        assert datetime.fromisoformat(entry["at"]).utcoffset() == timedelta(0)
        assert entry["snapshot"] == {
            k: v for k, v in saved.items() if k not in {"overdue", "owner_active"}
        }
    assert (await api("GET", f"/{run}/report"))["actions"] == [validated]
    exported = (await api("GET", f"/{run}/export"))["actions"]
    assert exported == [{**validated, "history": history}]
    markdown = await api("GET", f"/{run}/report.md")
    assert "## Improvement Actions" in markdown
    for heading in ("Identified (0)", "In progress (0)", "Closed (0)", "Validated (1)"):
        assert f"### {heading}" in markdown
    assert fields["title"] in markdown and validate["retest_outcome"] in markdown
    reopened = await api("PUT", path, {**edit, "revision": 4})
    assert reopened["overdue"] and reopened["status"] == "in_progress"
    assert (await api("GET", f"{path}/history"))[:4] == history


async def test_only_released_evidence_in_the_source_run_is_eligible(
    api, fields, active_exercise, draft_exercise
):
    run, other = active_exercise.id, draft_exercise.id
    base = f"/{run}/actions"
    report = {**fields, "source": "report"}
    # Keep the assignee valid in both runs so the draft and source checks stand alone.
    await api("POST", f"/{other}/members", {"user_id": fields["owner_id"]}, status=201)
    await api("POST", f"/{other}/actions", report, status=422)
    await api("PUT", f"/{run}", {"debrief_notes": "Saved observation"})
    injects = await api("GET", f"/{run}/injects")
    first = next(i for i in injects if i["scenario_node_id"] == "inject_01")
    inject = {**fields, "source": "inject", "source_inject_id": first["id"]}
    for invalid in (
        inject,
        {**fields, "source": "inject"},
        {**inject, "source_inject_id": 2147483647},
        {**report, "source_inject_id": first["id"]},
        {**fields, "source": "debrief", "source_excerpt": "Invented note"},
        {**report, "title": " "},
        {**report, "due_date": None},
        {**report, "owner_id": None},
        {**report, "owner_id": 2147483647},
    ):
        await api("POST", base, invalid, status=422)
    assert (await api("GET", base))["actions"] == []
    await api("POST", f"/{run}/injects/{first['id']}/release")
    action = await api("POST", base, inject, status=201)
    assert first["title"] in action["source_label"]
    await api("POST", f"/{other}/start")
    await api("POST", f"/{other}/actions", inject, status=422)
    edit = {**fields, "revision": 1, "status": "in_progress"}
    for prefix in (f"/{other}/actions/{action['id']}", f"{base}/2147483647"):
        await api("GET", f"{prefix}/history", status=404)
        await api("PUT", prefix, edit, status=404)
    path = f"{base}/{action['id']}"
    await api("PUT", path, {**edit, "source": "report"}, status=422)
    await api("PATCH", path, edit, status=405)
    await api("DELETE", path, status=405)


async def test_assignment_does_not_grant_access_and_inactive_owner_requires_reassignment(
    api,
    fields,
    active_exercise,
    facilitator,
    participant,
    participant_token,
    second_facilitator,
    second_facilitator_token,
    session,
):
    run, creator, other = active_exercise.id, facilitator.id, second_facilitator.id
    base = f"/{run}/actions"
    report = {**fields, "source": "report"}
    choices = await api("GET", base)
    assert {u["id"] for u in choices["owners"]} == {creator, fields["owner_id"]}
    await api("POST", base, {**report, "owner_id": other}, status=422)
    created = await api("POST", base, report, status=201)
    path = f"{base}/{created['id']}"
    edit = {**fields, "revision": 1, "status": "in_progress"}
    for token in (participant_token, second_facilitator_token):
        for url in (base, f"{path}/history", f"/{run}/report", f"/{run}/export"):
            await api("GET", url, token=token, status=403)
        await api("POST", base, report, token=token, status=403)
        await api("PUT", path, edit, token=token, status=403)
    await api("POST", f"/{run}/members", {"user_id": other}, status=201)
    participant.is_active = False
    await session.commit()
    listed = await api("GET", base, token=second_facilitator_token)
    assert {o["id"] for o in listed["owners"]} == {creator, other}
    assert listed["actions"][0]["owner_active"] is False
    await api("POST", base, report, status=422)
    await api("PUT", path, edit, status=422)
    changed = await api("PUT", path, {**edit, "owner_id": creator}, token=second_facilitator_token)
    assert changed["owner_active"] and changed["updated_by"] == other
    history = await api("GET", f"{path}/history")
    assert [h["snapshot"]["owner_id"] for h in history] == [fields["owner_id"], creator]


async def test_validation_requires_prior_closure_and_accessible_completed_retest(
    api, fields, active_exercise, draft_exercise, sample_scenario, second_facilitator_token
):
    run, other = active_exercise.id, draft_exercise.id
    hidden = await api(
        "POST",
        "",
        {"scenario_id": sample_scenario.id, "title": "Private"},
        token=second_facilitator_token,
        status=201,
    )
    for step in ("start", "complete"):
        await api("POST", f"/{hidden['id']}/{step}", token=second_facilitator_token)
    await api("POST", f"/{run}/complete")
    base = f"/{run}/actions"
    action = await api("POST", base, {**fields, "source": "report"}, status=201)
    path = f"{base}/{action['id']}"
    closed = {**fields, "revision": 1, "status": "closed", "evidence": "Call log"}
    validate = {
        **closed,
        "revision": 2,
        "status": "validated",
        "retest_exercise_id": other,
        "retest_outcome": "Passed",
    }
    await api("PUT", path, closed)
    await api("POST", f"/{other}/start")
    assert (await api("GET", base))["retests"] == []
    for invalid in (other, run, hidden["id"], 2147483647):
        await api("PUT", path, {**validate, "retest_exercise_id": invalid}, status=422)
    await api("POST", f"/{other}/complete")
    assert [r["id"] for r in (await api("GET", base))["retests"]] == [other]
    for invalid in ({"retest_outcome": " "}, {"retest_exercise_id": None}):
        await api("PUT", path, {**validate, **invalid}, status=422)
    second = await api("POST", base, {**fields, "source": "report"}, status=201)
    await api("PUT", f"{base}/{second['id']}", {**validate, "revision": 1}, status=422)
    assert len(await api("GET", f"{path}/history")) == 2


async def test_older_run_is_not_a_retest(api, fields, active_exercise, draft_exercise):
    earlier, later = active_exercise.id, draft_exercise.id
    await api("POST", f"/{earlier}/complete")
    await api("POST", f"/{later}/members", {"user_id": fields["owner_id"]}, status=201)
    await api("POST", f"/{later}/start")
    base = f"/{later}/actions"
    action = await api("POST", base, {**fields, "source": "report"}, status=201)
    assert (await api("GET", base))["retests"] == []
    await api(
        "PUT",
        f"{base}/{action['id']}",
        {
            **fields,
            "revision": 1,
            "status": "in_progress",
            "retest_exercise_id": earlier,
            "retest_outcome": "Predates the exercise",
        },
        status=422,
    )


async def test_admin_can_take_over_without_changing_a_completed_roster(
    api, fields, active_exercise, facilitator, participant, admin, admin_token, session
):
    run, new_owner = active_exercise.id, admin.id
    base = f"/{run}/actions"
    await api("POST", f"/{run}/complete")
    created = await api("POST", base, {**fields, "source": "report"}, status=201)
    before = await api("GET", f"/{run}/members", token=admin_token)
    participant.is_active = facilitator.is_active = False
    await session.commit()
    register = await api("GET", base, token=admin_token)
    assert [person["id"] for person in register["owners"]] == [new_owner]
    assert not register["actions"][0]["owner_active"]
    await api(
        "PUT",
        f"{base}/{created['id']}",
        {**fields, "revision": 1, "owner_id": new_owner, "status": "in_progress"},
        token=admin_token,
    )
    assert (await api("GET", base, token=admin_token))["actions"][0]["owner_active"]
    assert await api("GET", f"/{run}/members", token=admin_token) == before


async def test_reassignment_retains_a_reference_without_granting_retest_access(
    api,
    fields,
    active_exercise,
    facilitator,
    sample_scenario,
    second_facilitator_token,
    admin_token,
):
    base = f"/{active_exercise.id}/actions"
    original = await api("POST", base, {**fields, "source": "report"}, status=201)
    path = f"{base}/{original['id']}"
    other = await api(
        "POST",
        "",
        {"scenario_id": sample_scenario.id, "title": "Private retest"},
        token=second_facilitator_token,
        status=201,
    )
    for step in ("start", "complete"):
        await api("POST", f"/{other['id']}/{step}", token=second_facilitator_token)
    result = {
        **fields,
        "status": "closed",
        "evidence": "Call log",
        "retest_exercise_id": other["id"],
        "retest_outcome": "Confirmed",
    }
    await api("PUT", path, {**result, "revision": 1}, token=admin_token)
    register = await api("GET", base)
    assert register["retests"] == []
    assert register["actions"][0]["retest_outcome"] == "Confirmed"
    assert "Private retest" not in str(register)
    await api("GET", f"/{other['id']}", status=403)
    reassigned = {**result, "revision": 2, "owner_id": facilitator.id}
    for change in ({"retest_outcome": "Altered"}, {"status": "validated"}):
        await api("PUT", path, {**reassigned, **change}, status=422)
    saved = await api("PUT", path, reassigned)
    assert saved["owner_id"] == facilitator.id and saved["retest_exercise_id"] == other["id"]
