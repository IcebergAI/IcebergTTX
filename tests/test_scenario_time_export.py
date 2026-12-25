"""The JSON export preserves explicit narrative times without changing legacy rows."""

from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise
from app.models.inject import Inject


async def test_export_includes_only_configured_scenario_times(
    session: AsyncSession, client: AsyncClient, draft_exercise: Exercise, facilitator_token: str
) -> None:
    eid = draft_exercise.id
    assert eid is not None
    for title, offset in [("Legacy", None), ("Backstory", -120), ("Origin", 0), ("Later", 185)]:
        session.add(
            Inject(
                exercise_id=eid,
                title=title,
                content="Brief",
                release_offset_minutes=20,
                scenario_time_offset_minutes=offset,
            )
        )
    await session.commit()

    response = await client.get(
        f"/api/exercises/{eid}/export",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    assert response.status_code == 200
    rows = {row["title"]: row for row in response.json()["injects"]}
    key = "scenario_time_offset_minutes"
    assert key not in rows["Legacy"]
    assert [rows[name][key] for name in ("Backstory", "Origin", "Later")] == [-120, 0, 185]
    assert rows["Origin"]["released_at"] is None
