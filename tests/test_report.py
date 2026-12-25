"""Tests for the generated after-action report + executive summary (#113)."""

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlalchemy import text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.communication import CommDirection, Communication
from app.models.exercise import ExerciseState
from app.models.inject import Inject, InjectState
from app.models.response import Response
from app.models.user import User, UserRole
from app.services.auth_service import hash_password
from app.services.report_service import build_report
from app.services.timeline_service import load_exercise_bundle


def _bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _fake_provider(text: str, label: str = "test:model"):
    provider = MagicMock()
    provider.llm_model_label = label
    provider.complete = AsyncMock(return_value=text)
    return provider


async def _seed_completed(session: AsyncSession, exercise, participant) -> None:
    inject = Inject(
        exercise_id=exercise.id,
        scenario_node_id="inject_01",
        title="Multiple Workstations Locked",
        content="Ransom notes on finance machines.",
        target_teams=["it_ops"],
        state=InjectState.released,
        released_at=datetime(2026, 1, 1, 9, 1, tzinfo=UTC),
        released_by=exercise.created_by,
    )
    session.add(inject)
    await session.commit()
    await session.refresh(inject)

    session.add(
        Response(
            inject_id=inject.id,
            exercise_id=exercise.id,
            user_id=participant.id,
            content="We isolate the affected hosts immediately.",
            selected_option="isolate",
            submitted_at=datetime(2026, 1, 1, 9, 3, tzinfo=UTC),
        )
    )
    session.add(
        Communication(
            exercise_id=exercise.id,
            direction=CommDirection.outbound,
            external_entity="ICO",
            subject="Breach notification",
            body="Notifying the regulator of a suspected breach.",
            sent_at=datetime(2026, 1, 1, 9, 5, tzinfo=UTC),
        )
    )
    exercise.debrief_notes = "Containment was fast; the notification decision lagged."
    session.add(exercise)
    await session.commit()


async def test_report_names_every_actor_without_loading_unrelated_users(
    session: AsyncSession, active_exercise, participant: User
):
    """The bundle loads only the users an exercise references — enough to name every actor,
    but never the whole instance roster (#245)."""
    await _seed_completed(session, active_exercise, participant)
    unrelated = User(
        email="unrelated@example.com",
        display_name="Not In This Exercise",
        hashed_password=hash_password("password1234"),
        role=UserRole.participant,
    )
    session.add(unrelated)
    await session.commit()
    await session.refresh(unrelated)

    bundle = await load_exercise_bundle(session, active_exercise.id)
    assert bundle is not None
    loaded = {u.id for u in bundle.users}
    # (b) the unrelated user is NOT loaded; the referenced actors ARE.
    assert unrelated.id not in loaded
    assert participant.id in loaded
    assert active_exercise.created_by in loaded

    report = await build_report(session, active_exercise.id, bundle=bundle)
    serialised = json.dumps(report)
    # (a) every actor is named — no "User #<id>" fallback anywhere in the report.
    assert "User #" not in serialised
    assert "Not In This Exercise" not in serialised


async def test_report_markdown_assembles_sections(
    client: AsyncClient, facilitator_token: str, session: AsyncSession, active_exercise, participant
):
    await _seed_completed(session, active_exercise, participant)

    r = await client.get(
        f"/api/exercises/{active_exercise.id}/report.md", headers=_bearer(facilitator_token)
    )
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/markdown")
    assert "attachment" in r.headers["content-disposition"]
    md = r.text
    assert "# After-Action Report" in md
    assert "## Decision Summary" in md
    assert "Multiple Workstations Locked" in md
    assert "We isolate the affected hosts immediately." in md
    assert "## Communications Log" in md
    assert "Breach notification" in md
    assert "## Debrief" in md
    assert "notification decision lagged" in md
    # No summary drafted → no executive-summary section.
    assert "## Executive Summary" not in md


async def test_report_empty_sections_collapse(
    client: AsyncClient, facilitator_token: str, draft_exercise
):
    r = await client.get(
        f"/api/exercises/{draft_exercise.id}/report.md", headers=_bearer(facilitator_token)
    )
    assert r.status_code == 200
    md = r.text
    assert "No injects were released." in md
    assert "No communications were sent." in md


async def test_report_counts_attendance_by_enrolled_role_and_participant_team(
    client: AsyncClient,
    facilitator_token: str,
    session: AsyncSession,
    active_exercise,
    participant: User,
):
    """Attendance roles are snapshots; later global role edits cannot rewrite an AAR."""
    from app.services.exercise_service import enrol_member

    co_facilitator = User(
        email="cofacilitator@example.com",
        display_name="Co-facilitator",
        hashed_password=hash_password("password1234"),
        role=UserRole.facilitator,
    )
    observer = User(
        email="observer@example.com",
        display_name="Observer",
        hashed_password=hash_password("password1234"),
        role=UserRole.observer,
    )
    legal_participant = User(
        email="legal-participant@example.com",
        display_name="Legal Participant",
        hashed_password=hash_password("password1234"),
        role=UserRole.participant,
        team="legal",
    )
    unassigned_participant = User(
        email="unassigned-participant@example.com",
        display_name="Unassigned Participant",
        hashed_password=hash_password("password1234"),
        role=UserRole.participant,
    )
    session.add_all(
        [co_facilitator, observer, legal_participant, unassigned_participant]
    )
    await session.commit()
    for user in (co_facilitator, observer, legal_participant, unassigned_participant):
        await session.refresh(user)

    await enrol_member(session, exercise=active_exercise, user_id=co_facilitator.id)
    await enrol_member(session, exercise=active_exercise, user_id=observer.id)
    await enrol_member(session, exercise=active_exercise, user_id=legal_participant.id)
    await enrol_member(session, exercise=active_exercise, user_id=unassigned_participant.id)

    # Change every global role after enrolment. The report must retain the attendance
    # roles captured above (including the fixture participant's original role).
    participant.role = UserRole.facilitator
    co_facilitator.role = UserRole.participant
    observer.role = UserRole.participant
    legal_participant.role = UserRole.observer
    unassigned_participant.role = UserRole.observer
    session.add_all(
        [participant, co_facilitator, observer, legal_participant, unassigned_participant]
    )
    await session.commit()

    headers = _bearer(facilitator_token)
    response = await client.get(
        f"/api/exercises/{active_exercise.id}/report", headers=headers
    )
    assert response.status_code == 200
    report = response.json()
    assert report["participant_count"] == 3
    assert report["facilitator_count"] == 1
    assert report["observer_count"] == 1
    assert report["member_count"] == 5
    assert {team["id"]: team["participant_count"] for team in report["teams"]} == {
        "it_ops": 1,
        "legal": 1,
    }
    assert report["unassigned_participant_count"] == 1
    assert (
        sum(team["participant_count"] for team in report["teams"])
        + report["unassigned_participant_count"]
        == report["participant_count"]
    )

    markdown = (
        await client.get(
            f"/api/exercises/{active_exercise.id}/report.md", headers=headers
        )
    ).text
    assert "**Participants:** 3" in markdown
    assert "**Facilitators:** 1" in markdown
    assert "**Observers:** 1" in markdown
    assert "**Total enrolled:** 5" in markdown
    assert "IT Ops (1), Legal (1), Unassigned / other (1)" in markdown


async def test_report_has_zeroed_role_and_team_counts_for_empty_membership(
    client: AsyncClient, facilitator_token: str, draft_exercise
):
    response = await client.get(
        f"/api/exercises/{draft_exercise.id}/report",
        headers=_bearer(facilitator_token),
    )
    assert response.status_code == 200
    report = response.json()
    assert report["member_count"] == 0
    assert report["participant_count"] == 0
    assert report["facilitator_count"] == 0
    assert report["observer_count"] == 0
    assert report["unassigned_participant_count"] == 0
    assert all(team["participant_count"] == 0 for team in report["teams"])


async def test_report_owner_scoping(
    client: AsyncClient,
    second_facilitator_token: str,
    participant_token: str,
    active_exercise,
):
    for path in (f"/api/exercises/{active_exercise.id}/report",
                 f"/api/exercises/{active_exercise.id}/report.md"):
        r1 = await client.get(path, headers=_bearer(second_facilitator_token))
        r2 = await client.get(path, headers=_bearer(participant_token))
        assert r1.status_code == 403
        assert r2.status_code == 403


async def test_summary_unavailable_without_provider(
    client: AsyncClient, facilitator_token: str, active_exercise
):
    url = f"/api/exercises/{active_exercise.id}/report/summary"
    hdr = _bearer(facilitator_token)
    # No provider → drafting is unavailable and the POST is rejected.
    with patch("app.routers.exercises.active_provider", return_value=None):
        state = await client.get(url, headers=hdr)
        assert state.status_code == 200
        assert state.json()["available"] is False
        assert state.json()["summary"] is None

        post = await client.post(url, headers=hdr)
        assert post.status_code == 409


async def test_summary_requires_exercise_llm_opt_in(
    client: AsyncClient, facilitator_token: str, active_exercise
):
    url = f"/api/exercises/{active_exercise.id}/report/summary"
    # Provider present but the exercise's AI toggle is off (default) → still 409.
    with patch("app.routers.exercises.active_provider", return_value=_fake_provider("x")):
        post = await client.post(url, headers=_bearer(facilitator_token))
        assert post.status_code == 409


async def test_generate_and_edit_executive_summary(
    client: AsyncClient,
    facilitator: User,
    facilitator_token: str,
    session: AsyncSession,
    sample_scenario,
    participant,
):
    from app.services.exercise_service import create_exercise, enrol_member, transition_state
    from app.services.llm_service import _run_summary_pipeline
    from app.services.report_service import executive_summary_for_exercise

    ex = await create_exercise(
        session,
        scenario_id=sample_scenario.id,
        title="AI Exercise",
        created_by=facilitator.id,
        llm_enabled=True,
    )
    await enrol_member(session, exercise=ex, user_id=participant.id)
    await transition_state(session, ex, ExerciseState.active)
    await _seed_completed(session, ex, participant)

    worker = AsyncSession(
        await session.connection(), expire_on_commit=False, join_transaction_mode="create_savepoint"
    )
    transactions = []

    async def complete(*args, **kwargs):
        transactions.append(worker.in_transaction())
        return "The team contained the incident quickly."

    provider = _fake_provider("")
    provider.complete.side_effect = complete
    with (
        patch("app.services.llm_service.active_provider", return_value=provider),
        patch("app.services.llm_service.AsyncSession", return_value=worker),
    ):
        await _run_summary_pipeline(ex.id)
    assert transactions == [False]
    summary = await executive_summary_for_exercise(session, ex.id)
    assert summary is not None
    assert summary.llm_model == "test:model"
    assert summary.edited is False

    # The summary now appears in the report and its state.
    md_resp = await client.get(
        f"/api/exercises/{ex.id}/report.md", headers=_bearer(facilitator_token)
    )
    md = md_resp.text
    assert "## Executive Summary" in md
    assert "contained the incident quickly" in md

    # Facilitator edits it → edited flag flips.
    patched = await client.patch(
        f"/api/exercises/{ex.id}/report/summary",
        json={"summary_text": "Revised executive summary."},
        headers=_bearer(facilitator_token),
    )
    assert patched.status_code == 200
    assert patched.json()["edited"] is True
    assert patched.json()["summary_text"] == "Revised executive summary."


@pytest.mark.parametrize("edit_at", ["queued", "provider"])
async def test_summary_redraft_preserves_newer_facilitator_edit(
    client: AsyncClient,
    facilitator_token: str,
    session: AsyncSession,
    active_exercise,
    edit_at: str,
):
    from app.models.report_summary import ExecutiveSummary
    from app.services.llm_service import _run_summary_pipeline

    active_exercise.llm_enabled = True
    original = ExecutiveSummary(
        exercise_id=active_exercise.id,
        summary_text="First facilitator revision",
        llm_model="test:original",
        edited=True,
    )
    session.add(original)
    await session.commit()
    generated_at = original.generated_at
    url = f"/api/exercises/{active_exercise.id}/report/summary"
    headers = _bearer(facilitator_token)

    async def enqueue():
        with (
            patch("app.routers.exercises.active_provider", return_value=_fake_provider("")),
            patch("app.services.task_queue.defer_job_once", return_value=True) as defer,
        ):
            response = await client.post(url, headers=headers)
        assert response.status_code == 202
        assert response.json()["status"] == "accepted"
        defer.assert_awaited_once()
        payload = json.dumps(defer.await_args.kwargs["args"])
        assert original.summary_text not in payload
        return json.loads(payload)

    async def save_edit():
        response = await client.patch(
            url, headers=headers, json={"summary_text": "Second facilitator revision"}
        )
        assert response.status_code == 200
        assert response.json()["edited"] is True

    async def run(args, provider):
        worker = AsyncSession(
            await session.connection(),
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        with (
            patch("app.services.llm_service.active_provider", return_value=provider),
            patch("app.services.llm_service.AsyncSession", return_value=worker),
        ):
            await _run_summary_pipeline(**args)
        # Read the worker's writes, not the API session's cached copy.
        await session.refresh(original)

    async def edit_during_completion(*args, **kwargs):
        await save_edit()
        return "Stale AI draft"

    queued = await enqueue()
    stale = _fake_provider("Stale AI draft")
    if edit_at == "queued":
        await save_edit()
    else:
        stale.complete.side_effect = edit_during_completion
    await run(queued, stale)
    assert stale.complete.await_count == (0 if edit_at == "queued" else 1)
    assert original.summary_text == "Second facilitator revision"
    assert original.edited is True
    assert original.generated_at == generated_at
    assert original.llm_model == "test:original"

    # A legacy job has no record of which edit it was meant to replace.
    legacy = _fake_provider("Unversioned job")
    await run({"exercise_id": active_exercise.id}, legacy)
    legacy.complete.assert_not_awaited()
    assert original.summary_text == "Second facilitator revision"

    # An explicit redraft requested after that edit may replace it.
    fresh = _fake_provider("Requested AI redraft")
    await run(await enqueue(), fresh)
    fresh.complete.assert_awaited_once()
    assert original.summary_text == "Requested AI redraft"
    assert original.edited is False
    assert original.llm_model == "test:model"


async def test_concurrent_summary_generation_first_draft_wins(
    client: AsyncClient,
    facilitator: User,
    session: AsyncSession,
    sample_scenario,
    participant,
):
    """The loser of the exercise_id unique-constraint race must not die in the logs
    (#269): it rolls back, broadcasts nothing, and returns the winner's row."""
    from app.models.report_summary import ExecutiveSummary
    from app.services.exercise_service import create_exercise, enrol_member, transition_state
    from app.services.llm_service import generate_executive_summary

    ex = await create_exercise(
        session,
        scenario_id=sample_scenario.id,
        title="Race Exercise",
        created_by=facilitator.id,
        llm_enabled=True,
    )
    await enrol_member(session, exercise=ex, user_id=participant.id)
    await transition_state(session, ex, ExerciseState.active)
    await _seed_completed(session, ex, participant)
    # The loser's rollback expires every loaded instance; hold the id as a plain int.
    ex_id = ex.id
    assert ex_id is not None

    # The winner's draft is already committed...
    session.add(
        ExecutiveSummary(exercise_id=ex_id, summary_text="winner", llm_model="test:winner")
    )
    await session.commit()

    # ...but the loser raced past the pre-select before it landed: blind every
    # executivesummary SELECT until the loser has rolled back, so the create path
    # genuinely hits the unique constraint and the recovery select sees the truth.
    real_exec = session.exec
    real_rollback = session.rollback
    rolled_back = False

    class _Empty:
        def first(self):
            return None

        def one_or_none(self):
            return None

        def all(self):
            return []

    async def blinded_exec(statement, *args, **kwargs):
        if not rolled_back and "FROM executivesummary" in str(statement):
            return _Empty()
        return await real_exec(statement, *args, **kwargs)

    async def marking_rollback():
        nonlocal rolled_back
        rolled_back = True
        await real_rollback()

    with (
        patch(
            "app.services.llm_service.active_provider",
            return_value=_fake_provider("loser draft"),
        ),
        patch.object(session, "exec", blinded_exec),
        patch.object(session, "rollback", marking_rollback),
    ):
        summary = await generate_executive_summary(session, ex_id)

    assert rolled_back, "expected the loser to hit the unique constraint"
    assert summary is not None
    assert summary.summary_text == "winner"  # first draft wins
    rows = (
        await session.exec(
            select(ExecutiveSummary).where(ExecutiveSummary.exercise_id == ex_id)
        )
    ).all()
    assert len(rows) == 1


async def test_summary_endpoint_dedupes_inflight_requests(
    client: AsyncClient,
    facilitator: User,
    facilitator_token: str,
    session: AsyncSession,
    sample_scenario,
):
    """A double-click is one paid provider call, not two (#269).

    Since #213 the guard is a queueing lock rather than a process-local set, so it also
    holds when the two clicks land on different replicas — and one enqueued job, not one
    running task, is what "already-running" now means.
    """
    from app.services import task_queue
    from app.services.exercise_service import create_exercise, transition_state

    ex = await create_exercise(
        session,
        scenario_id=sample_scenario.id,
        title="Dedupe Exercise",
        created_by=facilitator.id,
        llm_enabled=True,
    )
    await transition_state(session, ex, ExerciseState.active)

    url = f"/api/exercises/{ex.id}/report/summary"
    hdr = _bearer(facilitator_token)
    with patch("app.routers.exercises.active_provider", return_value=_fake_provider("x")):
        first = await client.post(url, headers=hdr)
        second = await client.post(url, headers=hdr)

    assert first.status_code == 202 and first.json()["status"] == "accepted"
    assert second.status_code == 202 and second.json()["status"] == "already-running"

    connection = await session.connection()
    count = (
        await connection.execute(
            text(
                "SELECT count(*) FROM procrastinate_jobs "
                "WHERE task_name = :task AND queueing_lock = :lock"
            ),
            {"task": task_queue.TASK_GENERATE_SUMMARY, "lock": f"summary:{ex.id}"},
        )
    ).scalar_one()
    assert count == 1
