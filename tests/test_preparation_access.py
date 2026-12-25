"""Exercise preparation must honour membership changes during lock acquisition."""

from sqlmodel import select

from app.models.preparation import PreparationNotice
from app.services import exercise_service, preparation_service


async def test_removed_cofacilitator_cannot_write_after_waiting_for_lock(
    client, session, draft_exercise, second_facilitator, second_facilitator_token, monkeypatch
):
    eid, uid = draft_exercise.id, second_facilitator.id
    await exercise_service.enrol_member(session, exercise=draft_exercise, user_id=uid)
    lock = preparation_service.lock_configuration_owner

    async def remove_before_lock(db, exercise):
        # Model a removal committing after initial authorisation but before the lock.
        await exercise_service.remove_member(db, exercise=exercise, user_id=uid)
        return await lock(db, exercise)

    monkeypatch.setattr(preparation_service, "lock_configuration_owner", remove_before_lock)
    response = await client.post(
        f"/api/exercises/{eid}/preparation/rehearse",
        headers={"Authorization": f"Bearer {second_facilitator_token}"},
    )
    assert response.status_code == 403
    assert not await exercise_service.list_members(session, eid)
    notices = select(PreparationNotice).where(PreparationNotice.exercise_id == eid)
    assert not (await session.exec(notices)).all()
