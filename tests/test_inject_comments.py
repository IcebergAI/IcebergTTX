from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from httpx_ws import aconnect_ws
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise
from app.models.user import User, UserRole


async def _release_node(
    client: AsyncClient,
    token: str,
    exercise_id: int,
    scenario_node_id: str = "inject_01",
) -> dict:
    injects = (await client.get(
        f"/api/exercises/{exercise_id}/injects",
        headers={"Authorization": f"Bearer {token}"},
    )).json()
    inject = next(i for i in injects if i["scenario_node_id"] == scenario_node_id)
    return (await client.post(
        f"/api/exercises/{exercise_id}/injects/{inject['id']}/release",
        headers={"Authorization": f"Bearer {token}"},
    )).json()


async def _comment(
    client: AsyncClient,
    token: str,
    exercise_id: int,
    inject_id: int,
    content: str,
):
    return await client.post(
        f"/api/exercises/{exercise_id}/inject-comments",
        json={"inject_id": inject_id, "content": content},
        headers={"Authorization": f"Bearer {token}"},
    )


async def _advance_to_legal(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    exercise_id: int,
) -> None:
    inject = await _release_node(client, facilitator_token, exercise_id, "inject_01")
    response = await client.post(
        f"/api/exercises/{exercise_id}/responses",
        json={
            "inject_id": inject["id"],
            "content": "Escalate to legal.",
            "selected_option": "opt_a",
        },
        headers={"Authorization": f"Bearer {participant_token}"},
    )
    assert response.status_code == 201


async def _participant(
    session: AsyncSession,
    *,
    email: str,
    name: str,
    team: str,
) -> User:
    from app.services.auth_service import hash_password

    user = User(
        email=email,
        display_name=name,
        hashed_password=hash_password("pw"),
        role=UserRole.participant,
        team=team,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


def _token(user: User) -> str:
    from app.services.auth_service import create_access_token

    return create_access_token(subject=user.email, role=user.role.value)


async def test_team_members_can_comment_on_same_released_inject(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    from app.services.exercise_service import enrol_member

    other = (await _participant(
        session,
        email="second-it@example.com",
        name="Second IT",
        team="it_ops",
    ))
    await enrol_member(session, exercise=active_exercise, user_id=other.id)
    other_token = _token(other)
    inject = (await _release_node(client, facilitator_token, active_exercise.id))

    first = (await _comment(
        client,
        participant_token,
        active_exercise.id,
        inject["id"],
        " First analyst note. ",
    ))
    second = (await _comment(
        client,
        other_token,
        active_exercise.id,
        inject["id"],
        "Second analyst note.",
    ))

    assert first.status_code == 201
    assert first.json()["content"] == "First analyst note."
    assert second.status_code == 201

    visible = await client.get(
        f"/api/exercises/{active_exercise.id}/inject-comments",
        headers={"Authorization": f"Bearer {participant_token}"},
    )
    assert visible.status_code == 200
    assert [c["content"] for c in visible.json()] == [
        "First analyst note.",
        "Second analyst note.",
    ]
    assert {c["group_id"] for c in visible.json()} == {"it_ops"}


async def test_team_comments_are_scoped_to_the_commenters_team(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    session: AsyncSession,
):
    from app.services.exercise_service import enrol_member

    legal = (await _participant(
        session,
        email="legal-commenter@example.com",
        name="Legal Commenter",
        team="legal",
    ))
    await enrol_member(session, exercise=active_exercise, user_id=legal.id, group_id="legal")
    legal_token = _token(legal)

    it_inject = (await _release_node(client, facilitator_token, active_exercise.id, "inject_01"))
    response = await client.post(
        f"/api/exercises/{active_exercise.id}/responses",
        json={
            "inject_id": it_inject["id"],
            "content": "Escalate to legal.",
            "selected_option": "opt_a",
        },
        headers={"Authorization": f"Bearer {participant_token}"},
    )
    assert response.status_code == 201
    legal_inject = (await _release_node(client, facilitator_token, active_exercise.id, "inject_02"))

    assert (await _comment(
        client,
        participant_token,
        active_exercise.id,
        it_inject["id"],
        "IT team note.",
    )).status_code == 201
    assert (await _comment(
        client,
        legal_token,
        active_exercise.id,
        legal_inject["id"],
        "Legal team note.",
    )).status_code == 201

    it_rows = (await client.get(
        f"/api/exercises/{active_exercise.id}/inject-comments",
        headers={"Authorization": f"Bearer {participant_token}"},
    )).json()
    legal_rows = (await client.get(
        f"/api/exercises/{active_exercise.id}/inject-comments",
        headers={"Authorization": f"Bearer {legal_token}"},
    )).json()
    facilitator_rows = (await client.get(
        f"/api/exercises/{active_exercise.id}/inject-comments",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )).json()

    assert [c["content"] for c in it_rows] == ["IT team note."]
    assert [c["content"] for c in legal_rows] == ["Legal team note."]
    assert {c["content"] for c in facilitator_rows} == {
        "IT team note.",
        "Legal team note.",
    }


async def test_comment_on_wrong_team_inject_is_forbidden(
    client: AsyncClient,
    session: AsyncSession,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    from app.services.exercise_service import enrol_member

    exercise_id = active_exercise.id
    legal = await _participant(
        session,
        email="wrong-team-legal@example.com",
        name="Wrong Team Legal",
        team="legal",
    )
    await enrol_member(
        session,
        exercise=active_exercise,
        user_id=legal.id,
        group_id="legal",
    )
    await _advance_to_legal(
        client, facilitator_token, participant_token, exercise_id
    )
    legal_inject = await _release_node(
        client, facilitator_token, exercise_id, "inject_02"
    )

    response = (await _comment(
        client,
        participant_token,
        exercise_id,
        legal_inject["id"],
        "Can I see this?",
    ))

    assert response.status_code == 404


async def test_blank_comment_is_rejected(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    inject = (await _release_node(client, facilitator_token, active_exercise.id))

    response = (await _comment(client, participant_token, active_exercise.id, inject["id"], "   "))

    assert response.status_code == 422


async def test_ws_broadcasts_inject_comment_to_facilitator(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    inject = (await _release_node(client, facilitator_token, active_exercise.id))

    async with aconnect_ws(
        f"/ws/exercises/{active_exercise.id}",
        client,
        headers={"origin": "http://testserver", "cookie": f"access_token={facilitator_token}"},
    ) as ws:
        (await _comment(
            client,
            participant_token,
            active_exercise.id,
            inject["id"],
            "Live comment.",
        ))
        message = await ws.receive_json()

    assert message["type"] == "inject_comment_created"
    assert message["payload"]["inject_id"] == inject["id"]
    assert message["payload"]["content"] == "Live comment."


@pytest.mark.parametrize(
    ("thread", "targets", "state", "recipients"),
    [
        (None, None, "released", {"facilitator", "observer", "unassigned"}),
        ("it", None, "resolved", {"facilitator", "observer", "it"}),
        ("it", ["legal"], "released", {"facilitator", "observer"}),
        (None, None, "pending", {"facilitator"}),
    ],
)
async def test_live_comment_respects_thread_and_parent_inject(
    monkeypatch, thread, targets, state, recipients
):
    from app.models.inject import Inject, InjectState
    from app.models.inject_comment import InjectComment
    from app.services import ws_projector
    from app.services.domain_events import InjectCommentCreated
    from app.services.ws_manager import ConnectionManager

    manager = ConnectionManager()
    monkeypatch.setattr(ws_projector, "manager", manager)
    sockets = {}
    for user_id, (name, role, group) in enumerate([
        ("facilitator", "facilitator", None),
        ("observer", "observer", None),
        ("unassigned", "participant", None),
        ("it", "participant", "it"),
        ("legal", "participant", "legal"),
    ], start=1):
        sockets[name] = AsyncMock()
        await manager.connect(sockets[name], 1, user_id, role, group)

    inject = Inject(
        id=2, exercise_id=1, title="Brief", content="Text",
        state=InjectState(state), target_teams=targets,
    )
    comment = InjectComment(
        id=3, exercise_id=1, inject_id=2, user_id=6, content="Note", group_id=thread,
    )
    rows = {(Inject, 2): inject, (InjectComment, 3): comment}
    session = AsyncMock()
    session.get.side_effect = lambda model, key: rows.get((model, key))
    await ws_projector.on_inject_comment_created(
        session, InjectCommentCreated(exercise_id=1, comment_id=3)
    )
    for name, socket in sockets.items():
        assert socket.send_json.await_count == int(name in recipients), name


# ── Query-count ceilings (#263) ───────────────────────────────────────────────


async def _seed_comments(
    session: AsyncSession,
    exercise_id: int,
    inject_id: int,
    user_id: int,
    count: int,
    prefix: str,
) -> None:
    from app.models.inject_comment import InjectComment

    for i in range(count):
        session.add(
            InjectComment(
                exercise_id=exercise_id,
                inject_id=inject_id,
                user_id=user_id,
                group_id="it_ops",
                content=f"{prefix} {i}",
            )
        )
    await session.commit()


async def test_listing_comments_does_not_scale_queries_with_thread_size(
    client: AsyncClient,
    session: AsyncSession,
    participant: User,
    facilitator_token: str,
    active_exercise: Exercise,
    count_statements,
):
    """Each comment cost an inject fetch, a membership lookup, and an author fetch (#263)."""
    assert participant.id is not None and active_exercise.id is not None
    headers = {"Authorization": f"Bearer {facilitator_token}"}
    url = f"/api/exercises/{active_exercise.id}/inject-comments"
    inject = await _release_node(client, facilitator_token, active_exercise.id)

    await _seed_comments(
        session, active_exercise.id, inject["id"], participant.id, 3, "small"
    )
    with count_statements() as small:
        r = await client.get(url, headers=headers)
    assert r.status_code == 200
    assert len(r.json()) == 3

    await _seed_comments(
        session, active_exercise.id, inject["id"], participant.id, 15, "large"
    )
    with count_statements() as large:
        r = await client.get(url, headers=headers)
    assert r.status_code == 200
    assert len(r.json()) == 18

    assert len(large) == len(small)


async def test_comment_list_still_scopes_by_team_after_batching(
    client: AsyncClient,
    session: AsyncSession,
    facilitator_token: str,
    participant_token: str,
    participant: User,
    active_exercise: Exercise,
):
    """Batching must not widen visibility: another team's thread stays hidden."""
    from app.models.inject_comment import InjectComment

    assert participant.id is not None and active_exercise.id is not None
    inject = await _release_node(client, facilitator_token, active_exercise.id)
    assert (
        await _comment(
            client, participant_token, active_exercise.id, inject["id"], "ours"
        )
    ).status_code == 201
    session.add(
        InjectComment(
            exercise_id=active_exercise.id,
            inject_id=inject["id"],
            user_id=participant.id,
            group_id="legal",
            content="theirs",
        )
    )
    await session.commit()

    mine = (
        await client.get(
            f"/api/exercises/{active_exercise.id}/inject-comments",
            headers={"Authorization": f"Bearer {participant_token}"},
        )
    ).json()
    assert [c["content"] for c in mine] == ["ours"]
    assert all(c["author_name"] == participant.display_name for c in mine)

    all_of_them = (
        await client.get(
            f"/api/exercises/{active_exercise.id}/inject-comments",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
    ).json()
    assert {c["content"] for c in all_of_them} == {"ours", "theirs"}
