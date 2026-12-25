"""Narrative times annotate the after-action report without changing the audit order."""

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.communication import CommDirection, Communication
from app.models.exercise import Exercise
from app.models.inject import Inject, InjectState


async def test_report_keeps_release_order_and_labels_only_timed_events(
    session: AsyncSession, client: AsyncClient, active_exercise: Exercise, facilitator_token: str
) -> None:
    eid = active_exercise.id
    assert eid is not None
    start = datetime(2026, 1, 1, 9, tzinfo=UTC)
    rows = [
        Inject(
            exercise_id=eid,
            title=title,
            content="Brief",
            state=InjectState.released,
            released_at=start + timedelta(minutes=index),
            scenario_time_offset_minutes=offset,
        )
        for index, (title, offset) in enumerate(
            [("Update", 185), ("Backstory", -60), ("Origin", 0), ("Legacy", None)]
        )
    ]
    session.add_all(reversed(rows))
    await session.flush()
    for index, parent in enumerate([rows[2].id, None]):
        session.add(
            Communication(
                exercise_id=eid,
                direction=CommDirection.inbound,
                subject=f"Call {index}",
                body="Message",
                sent_at=start + timedelta(minutes=4 + index),
                triggered_by_inject_id=parent,
            )
        )
    await session.commit()

    url = f"/api/exercises/{eid}/report"
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    response = await client.get(url, headers=headers)
    assert response.status_code == 200
    report = response.json()
    key = "scenario_time_offset_minutes"
    injects = report["injects"]
    assert [row["title"] for row in injects] == [row.title for row in rows]
    assert [row[key] for row in injects[:3]] == [185, -60, 0]
    assert key not in injects[3]
    triggered, standalone = report["communications"]
    assert triggered[key] == 0
    assert key not in standalone

    markdown = await client.get(f"{url}.md", headers=headers)
    assert markdown.status_code == 200
    lines = markdown.text.splitlines()
    releases = [line for line in lines if line.startswith("*Released ")]
    assert releases == [
        "*Released 2026-01-01T09:00:00+00:00 by system · Scenario T+3h 05m.*",
        "*Released 2026-01-01T09:01:00+00:00 by system · Scenario T-1h.*",
        "*Released 2026-01-01T09:02:00+00:00 by system · Scenario T+0m.*",
        "*Released 2026-01-01T09:03:00+00:00 by system.*",
    ]
    assert "- **[inbound]** Call 0 — 2026-01-01T09:04:00+00:00 · Scenario T+0m" in lines
    assert "- **[inbound]** Call 1 — 2026-01-01T09:05:00+00:00" in lines
