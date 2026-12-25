import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest
from httpx import AsyncClient
from httpx_ws import WebSocketDisconnect
from httpx_ws import aconnect_ws as _aconnect_ws
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.exercise import Exercise
from app.models.user import User, UserRole
from app.services.auth_service import create_access_token, hash_password
from app.services.ws_manager import ConnectionManager

# ── Helpers ───────────────────────────────────────────────────────────────────

# The app's ASGI test client uses base_url http://testserver, so a matching
# Origin passes the CSWSH check (host == request Host == "testserver").
SAME_ORIGIN = {"origin": "http://testserver"}


def _cookie_headers(token: str, origin: str = "http://testserver") -> dict[str, str]:
    """Upgrade headers for the browser cookie path: the access_token cookie plus an
    Origin. (aconnect_ws does not replay the client cookie jar, so set it here.)"""
    return {"origin": origin, "cookie": f"access_token={token}"}


def _ws_url(exercise_id: int, token: str) -> str:
    """Legacy test helper; the adapter below moves this value into a cookie."""
    return f"/ws/exercises/{exercise_id}?token={token}"


def _ws_path(exercise_id: int) -> str:
    """URL with no token — the browser cookie-auth path (#68)."""
    return f"/ws/exercises/{exercise_id}"


def aconnect_ws(url: str, client: AsyncClient, **kwargs):
    """Keep old call sites cookie-authenticated without sending URL credentials."""
    parsed = urlsplit(url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    token = query.pop("token", None)
    if token:
        headers = dict(kwargs.pop("headers", {}))
        headers = {**_cookie_headers(token), **headers}
        kwargs["headers"] = headers
        url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment)
        )
    return _aconnect_ws(url, client, **kwargs)


# ── Connection ────────────────────────────────────────────────────────────────


async def test_close_user_connections_removes_and_closes_only_target_user():
    manager = ConnectionManager()
    target_one = AsyncMock()
    target_two = AsyncMock()
    unrelated = AsyncMock()
    await manager.connect(target_one, 1, user_id=42, role="facilitator", group_id=None)
    await manager.connect(target_two, 2, user_id=42, role="facilitator", group_id=None)
    await manager.connect(unrelated, 1, user_id=7, role="participant", group_id="it_ops")

    await manager.close_user_connections(42)

    target_one.close.assert_awaited_once_with(code=4003)
    target_two.close.assert_awaited_once_with(code=4003)
    unrelated.close.assert_not_awaited()
    assert all(c.user_id != 42 for room in manager._rooms.values() for c in room)
    assert any(c.user_id == 7 for room in manager._rooms.values() for c in room)


async def _never_returns(*args, **kwargs):
    """A coroutine that blocks forever — models a socket that never drains (TCP
    backpressure) or a close that hangs. wait_for cancels it at the timeout."""
    await asyncio.Event().wait()


async def test_send_to_many_prunes_stalled_socket_and_delivers_to_others(monkeypatch):
    """One stalled client must not block delivery to the others, and is pruned (#252)."""
    monkeypatch.setattr("app.services.ws_manager._SEND_TIMEOUT", 0.05)

    manager = ConnectionManager()
    stalled = AsyncMock()
    stalled.send_json = _never_returns
    healthy_one = AsyncMock()
    healthy_two = AsyncMock()
    # Stalled first: with the old serial loop the healthy sockets would never be reached.
    await manager.connect(stalled, 1, user_id=1, role="participant", group_id="it_ops")
    await manager.connect(healthy_one, 1, user_id=2, role="participant", group_id="it_ops")
    await manager.connect(healthy_two, 1, user_id=3, role="facilitator", group_id=None)

    msg = {"type": "inject_released"}
    # Outer bound: if the fan-out were still serial/unbounded this would hang, not pass.
    await asyncio.wait_for(manager.broadcast_to_exercise(1, msg), timeout=2)

    healthy_one.send_json.assert_awaited_once_with(msg)
    healthy_two.send_json.assert_awaited_once_with(msg)
    remaining = {id(c.ws) for room in manager._rooms.values() for c in room}
    assert id(stalled) not in remaining  # timed-out socket pruned
    assert {id(healthy_one), id(healthy_two)} <= remaining
    # The timed-out socket is CLOSED (not just removed) so its handler exits and the
    # client reconnects instead of becoming a zombie that misses every broadcast.
    stalled.close.assert_awaited_once()
    healthy_one.close.assert_not_awaited()
    healthy_two.close.assert_not_awaited()


async def test_prune_stale_bounds_hung_close_and_drops_empty_room(monkeypatch):
    """A hung ws.close() must not stall pruning (which would wedge the heartbeat loop),
    and an emptied room is dropped (#252)."""
    monkeypatch.setattr("app.services.ws_manager._CLOSE_TIMEOUT", 0.05)

    manager = ConnectionManager()
    hung = AsyncMock()
    hung.close = _never_returns
    fresh = AsyncMock()
    await manager.connect(hung, 1, user_id=1, role="participant", group_id="it_ops")
    await manager.connect(fresh, 2, user_id=2, role="participant", group_id="it_ops")
    manager._rooms[1][0].last_ping = datetime.now(UTC) - timedelta(seconds=200)

    await asyncio.wait_for(manager.prune_stale(), timeout=2)

    assert 1 not in manager._rooms  # stale socket's room removed despite the hung close
    assert 2 in manager._rooms and manager._rooms[2][0].ws is fresh


async def test_disconnect_drops_empty_room():
    """disconnect must not leave an empty room entry behind (#252)."""
    manager = ConnectionManager()
    ws = AsyncMock()
    await manager.connect(ws, 1, user_id=1, role="participant", group_id="it_ops")
    assert 1 in manager._rooms
    manager.disconnect(ws, 1)
    assert 1 not in manager._rooms


async def test_ws_connect_valid_token(
    client: AsyncClient, facilitator_token: str, active_exercise: Exercise
):
    async with aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client) as ws:
        await ws.send_json({"type": "ping"})
        msg = await ws.receive_json()
    assert msg["type"] == "pong"
    assert msg["exercise_id"] == active_exercise.id


async def test_ws_connect_invalid_token(client: AsyncClient, active_exercise: Exercise):
    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(_ws_url(active_exercise.id, "bad.token.here"), client) as ws:
            await ws.receive_json()


async def test_ws_query_token_is_not_accepted(
    client: AsyncClient,
    facilitator_token: str,
    active_exercise: Exercise,
):
    with pytest.raises(WebSocketDisconnect):
        async with _aconnect_ws(
            _ws_url(active_exercise.id, facilitator_token), client, headers=SAME_ORIGIN
        ) as ws:
            await ws.receive_json()


async def test_ws_connect_participant(
    client: AsyncClient, participant_token: str, active_exercise: Exercise
):
    async with aconnect_ws(_ws_url(active_exercise.id, participant_token), client) as ws:
        await ws.send_json({"type": "ping"})
        msg = await ws.receive_json()
    assert msg["type"] == "pong"


async def test_ws_connect_facilitator_preview_participant(
    client: AsyncClient, facilitator_token: str, active_exercise: Exercise
):
    url = f"{_ws_url(active_exercise.id, facilitator_token)}&view_role=participant&view_team=it_ops"
    async with aconnect_ws(url, client) as ws:
        await ws.send_json({"type": "ping"})
        msg = await ws.receive_json()
    assert msg["type"] == "pong"


async def test_ws_connect_nonmember_rejected(
    client: AsyncClient, session: AsyncSession, active_exercise: Exercise
):
    other = User(
        email="ws-nonmember@example.com",
        display_name="Nonmember",
        hashed_password=hash_password("pw"),
        role=UserRole.participant,
        team="it_ops",
    )
    session.add(other)
    await session.commit()
    await session.refresh(other)
    token = create_access_token(subject=other.email, role=other.role.value)

    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(_ws_url(active_exercise.id, token), client) as ws:
            await ws.receive_json()


# ── Heartbeat ─────────────────────────────────────────────────────────────────

async def test_ws_ping_pong(
    client: AsyncClient, facilitator_token: str, active_exercise: Exercise
):
    async with aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client) as ws:
        await ws.send_json({"type": "ping"})
        msg = await ws.receive_json()
        assert msg["type"] == "pong"
        assert "timestamp" in msg
        assert "payload" in msg


async def test_ws_heartbeat_rechecks_token_authorization(
    client: AsyncClient,
    facilitator: User,
    facilitator_token: str,
    active_exercise: Exercise,
):
    """A token revoked after upgrade is rejected on the next heartbeat."""
    resolver = AsyncMock(side_effect=[facilitator, None])
    with patch("app.routers.ws.resolve_user_from_token", resolver):
        async with aconnect_ws(
            _ws_url(active_exercise.id, facilitator_token), client
        ) as ws:
            await ws.send_json({"type": "ping"})
            with pytest.raises(WebSocketDisconnect) as exc_info:
                await ws.receive_json()
    assert resolver.await_count == 2
    # Token invalid/expired/revoked mid-session is a "who are you" failure, so it
    # closes 4001 (matching connect-time), not 4003 — the client redirects 4001 to
    # /login rather than showing an access-denied state (#264).
    assert exc_info.value.code == 4001


async def test_ws_broadcasts_canonical_exercise_state_change_after_commit(
    client: AsyncClient,
    facilitator: User,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    async with (
        aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client) as facilitator_ws,
        aconnect_ws(_ws_url(active_exercise.id, participant_token), client) as participant_ws,
    ):
        response = await client.post(
            f"/api/exercises/{active_exercise.id}/pause",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        assert response.status_code == 200
        facilitator_message = await facilitator_ws.receive_json()
        participant_message = await participant_ws.receive_json()

    assert facilitator_message == participant_message
    message = facilitator_message
    assert message["type"] == "exercise_state_change"
    assert message["exercise_id"] == active_exercise.id
    payload = message["payload"]
    assert payload["transition_id"] > 0
    assert payload["exercise_id"] == active_exercise.id
    assert payload["previous_state"] == "active"
    assert payload["new_state"] == "paused"
    assert payload["state"] == "paused"  # backwards-compatible alias
    assert payload["actor_id"] == facilitator.id
    assert payload["transitioned_at"] == message["timestamp"]
    assert payload["started_at"] == response.json()["started_at"]
    assert payload["ended_at"] is None


# ── Inject released event ─────────────────────────────────────────────────────

async def test_ws_receives_inject_released(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    # Create an inject first
    create_r = await client.post(
        f"/api/exercises/{active_exercise.id}/injects",
        json={"title": "WS Test Inject", "content": "What do you do?"},
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    inject_id = create_r.json()["id"]

    async with aconnect_ws(_ws_url(active_exercise.id, participant_token), client) as ws:
        await client.post(
            f"/api/exercises/{active_exercise.id}/injects/{inject_id}/release",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        msg = await ws.receive_json()

    assert msg["type"] == "inject_released"
    assert msg["payload"]["id"] == inject_id
    assert msg["payload"]["state"] == "released"
    assert "options" in msg["payload"]


async def test_ws_inject_released_redacts_branch_topology(
    client: AsyncClient,
    session: AsyncSession,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
):
    """The inject_released frame must not leak next_inject_id (branch topology) to
    participants or observers — node-level or per-option — while facilitators still
    receive it (#266). Exercises the broadcast facilitator_message role split."""
    from app.services.exercise_service import enrol_member

    # inject_01 is a scenario-backed it_ops inject whose opt_a maps to inject_02.
    injects = (await client.get(
        f"/api/exercises/{active_exercise.id}/injects",
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )).json()
    inject_id = next(i["id"] for i in injects if i["scenario_node_id"] == "inject_01")

    observer = User(
        email="ws-redact-observer@example.com",
        display_name="Observer",
        hashed_password=hash_password("pw"),
        role=UserRole.observer,
    )
    session.add(observer)
    await session.commit()
    await session.refresh(observer)
    await enrol_member(session, exercise=active_exercise, user_id=observer.id)
    observer_token = create_access_token(subject=observer.email, role=observer.role.value)

    async with (
        aconnect_ws(_ws_url(active_exercise.id, participant_token), client) as participant_ws,
        aconnect_ws(_ws_url(active_exercise.id, observer_token), client) as observer_ws,
        aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client) as facilitator_ws,
    ):
        await client.post(
            f"/api/exercises/{active_exercise.id}/injects/{inject_id}/release",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        participant_msg = await asyncio.wait_for(participant_ws.receive_json(), timeout=5)
        observer_msg = await asyncio.wait_for(observer_ws.receive_json(), timeout=5)
        facilitator_msg = await asyncio.wait_for(facilitator_ws.receive_json(), timeout=5)

    # Participant + observer: redacted — no branch topology, node-level or per-option.
    for msg in (participant_msg, observer_msg):
        assert msg["type"] == "inject_released"
        assert "next_inject_id" not in msg["payload"]
        assert msg["payload"]["options"], "options still present for choosing"
        for opt in msg["payload"]["options"]:
            assert "next_inject_id" not in opt

    # Facilitator: full frame retains the branch topology (console data).
    assert facilitator_msg["type"] == "inject_released"
    assert "next_inject_id" in facilitator_msg["payload"]
    opt_a = next(o for o in facilitator_msg["payload"]["options"] if o["id"] == "opt_a")
    assert opt_a["next_inject_id"] == "inject_02"


async def test_ws_team_targeted_inject_reaches_team_member(
    client: AsyncClient,
    facilitator_token: str,
    participant_token: str,
    active_exercise: Exercise,
    participant: User,
):
    """Participant on it_ops team receives inject targeted to it_ops."""
    assert participant.team == "it_ops"

    create_r = await client.post(
        f"/api/exercises/{active_exercise.id}/injects",
        json={
            "title": "IT Ops Only",
            "content": "For IT only",
            "target_teams": ["it_ops"],
        },
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    inject_id = create_r.json()["id"]

    async with aconnect_ws(_ws_url(active_exercise.id, participant_token), client) as ws:
        await client.post(
            f"/api/exercises/{active_exercise.id}/injects/{inject_id}/release",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        msg = await ws.receive_json()

    assert msg["type"] == "inject_released"
    assert msg["payload"]["target_teams"] == ["it_ops"]


async def test_ws_facilitator_always_receives_team_targeted(
    client: AsyncClient,
    facilitator_token: str,
    active_exercise: Exercise,
):
    """Facilitator receives team-targeted injects even though they have no team."""
    create_r = await client.post(
        f"/api/exercises/{active_exercise.id}/injects",
        json={
            "title": "IT Ops Only",
            "content": "For IT Ops only",
            "target_teams": ["it_ops"],
        },
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    inject_id = create_r.json()["id"]

    async with aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client) as ws:
        release = await client.post(
            f"/api/exercises/{active_exercise.id}/injects/{inject_id}/release",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        assert release.status_code == 200
        msg = await asyncio.wait_for(ws.receive_json(), timeout=5)

    assert msg["type"] == "inject_released"


async def test_ws_observer_receives_group_scoped_inject(
    client: AsyncClient,
    session: AsyncSession,
    facilitator_token: str,
    active_exercise: Exercise,
):
    """An observer (global read-visibility, no team) receives the live
    inject_released frame for a group-scoped inject, matching HTTP visibility (#38)."""
    from app.services.exercise_service import enrol_member

    observer = User(
        email="ws-observer@example.com",
        display_name="Observer",
        hashed_password=hash_password("pw"),
        role=UserRole.observer,
    )
    session.add(observer)
    await session.commit()
    await session.refresh(observer)
    await enrol_member(session, exercise=active_exercise, user_id=observer.id)
    token = create_access_token(subject=observer.email, role=observer.role.value)

    create_r = await client.post(
        f"/api/exercises/{active_exercise.id}/injects",
        json={
            "title": "IT Ops Only",
            "content": "For IT Ops",
            "target_teams": ["it_ops"],
        },
        headers={"Authorization": f"Bearer {facilitator_token}"},
    )
    inject_id = create_r.json()["id"]

    async with aconnect_ws(_ws_url(active_exercise.id, token), client) as ws:
        release = await client.post(
            f"/api/exercises/{active_exercise.id}/injects/{inject_id}/release",
            headers={"Authorization": f"Bearer {facilitator_token}"},
        )
        assert release.status_code == 200
        msg = await asyncio.wait_for(ws.receive_json(), timeout=5)

    assert msg["type"] == "inject_released"
    assert msg["payload"]["id"] == inject_id


async def test_ws_handshake_releases_db_session(
    client: AsyncClient,
    facilitator_token: str,
    active_exercise: Exercise,
):
    """Several concurrent sockets plus a concurrent HTTP request all succeed — the
    handshake no longer holds a pooled connection for the socket lifetime (#35).
    (Cannot reproduce true pool exhaustion here: the test engine uses NullPool.)"""
    import contextlib

    async with contextlib.AsyncExitStack() as stack:
        for _ in range(3):
            ws = await stack.enter_async_context(
                aconnect_ws(_ws_url(active_exercise.id, facilitator_token), client)
            )
            await ws.send_json({"type": "ping"})
            assert (await ws.receive_json())["type"] == "pong"
        # With sockets open, a normal HTTP request still obtains a DB connection.
        r = await client.get("/api/health")
        assert r.status_code == 200


async def test_ws_inactive_user_rejected(
    client: AsyncClient,
    session: AsyncSession,
    active_exercise: Exercise,
):
    inactive = User(
        email="inactive@example.com",
        display_name="Inactive",
        hashed_password=hash_password("pw"),
        role=UserRole.participant,
        is_active=False,
    )
    session.add(inactive)
    await session.commit()
    await session.refresh(inactive)

    token = create_access_token(subject=inactive.email, role=inactive.role.value)
    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(_ws_url(active_exercise.id, token), client) as ws:
            await ws.receive_json()


async def test_ws_participant_cannot_spoof_team_via_view_team(
    client: AsyncClient,
    participant: User,
    participant_token: str,
    active_exercise: Exercise,
):
    """A genuine participant passing a foreign view_team is still bucketed to
    their enrolled group, so they cannot subscribe to another team's broadcasts (#30)."""
    from app.services.ws_manager import manager

    url = f"{_ws_url(active_exercise.id, participant_token)}&view_team=legal"
    async with aconnect_ws(url, client) as ws:
        await ws.send_json({"type": "ping"})
        await ws.receive_json()
        mine = [
            c for c in manager._rooms.get(active_exercise.id, [])
            if c.user_id == participant.id
        ]
        assert mine, "participant connection should be registered"
        assert all(c.group_id == "it_ops" for c in mine)
        assert all(c.group_id != "legal" for c in mine)


async def test_ws_facilitator_preview_derives_group_from_view_team(
    client: AsyncClient,
    facilitator: User,
    facilitator_token: str,
    active_exercise: Exercise,
):
    """A real facilitator previewing as a participant *does* take the preview team (#30)."""
    from app.services.ws_manager import manager

    url = (
        f"{_ws_url(active_exercise.id, facilitator_token)}"
        "&view_role=participant&view_team=legal"
    )
    async with aconnect_ws(url, client) as ws:
        await ws.send_json({"type": "ping"})
        await ws.receive_json()
        mine = [
            c for c in manager._rooms.get(active_exercise.id, [])
            if c.user_id == facilitator.id
        ]
        assert mine and all(c.group_id == "legal" for c in mine)
        assert all(c.role == "participant" for c in mine)


# ── Cookie-based handshake + CSWSH (#68) ────────────────────────────────────────

async def test_ws_connect_via_cookie(
    client: AsyncClient, facilitator_token: str, active_exercise: Exercise
):
    """A browser authenticates the socket from the httpOnly access_token cookie —
    no token in the URL — as long as the Origin is trusted (#68)."""
    async with aconnect_ws(
        _ws_path(active_exercise.id), client, headers=_cookie_headers(facilitator_token)
    ) as ws:
        await ws.send_json({"type": "ping"})
        msg = await ws.receive_json()
    assert msg["type"] == "pong"
    assert msg["exercise_id"] == active_exercise.id


async def test_ws_cookie_foreign_origin_rejected(
    client: AsyncClient, facilitator_token: str, active_exercise: Exercise
):
    """CSWSH: a cookie-authenticated upgrade from an untrusted Origin is refused
    even though the cookie itself is valid."""
    headers = _cookie_headers(facilitator_token, origin="https://evil.example")
    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(_ws_path(active_exercise.id), client, headers=headers) as ws:
            await ws.receive_json()


async def test_ws_no_token_no_cookie_rejected(
    client: AsyncClient, active_exercise: Exercise
):
    """No ?token= and no cookie → the handshake is closed (4001)."""
    # The autouse fixture clears cookies; assert there is nothing to authenticate with.
    assert "access_token" not in client.cookies
    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(
            _ws_path(active_exercise.id), client, headers=SAME_ORIGIN
        ) as ws:
            await ws.receive_json()


async def test_ws_revoked_token_rejected(
    client: AsyncClient,
    session: AsyncSession,
    active_exercise: Exercise,
    facilitator: User,
):
    """The WS path now enforces token_valid_after revocation (#14) via the shared
    resolver — a token issued before the user's cutoff is refused."""
    facilitator.token_valid_after = datetime.now(UTC) + timedelta(hours=1)
    session.add(facilitator)
    await session.commit()

    stale = create_access_token(subject=facilitator.email, role=facilitator.role.value)
    with pytest.raises(WebSocketDisconnect):
        async with aconnect_ws(_ws_url(active_exercise.id, stale), client) as ws:
            await asyncio.wait_for(ws.receive_json(), timeout=5)


async def test_shared_brief_resolution_reaches_only_the_answering_context(
    client: AsyncClient,
    session: AsyncSession,
    active_exercise: Exercise,
    facilitator_token: str,
    participant_token: str,
    participant: User,
):
    from app.services.exercise_service import enrol_member

    async def enrol(name, group, role=UserRole.participant):
        user = User(
            email=f"{name}@example.com", display_name=name,
            hashed_password=participant.hashed_password, role=role,
        )
        session.add(user)
        await session.flush()
        await enrol_member(session, exercise=active_exercise, user_id=user.id, group_id=group)
        return create_access_token(subject=user.email, role=user.role.value)

    teammate = await enrol("teammate", "it_ops")
    legal = await enrol("legal", "legal")
    observer = await enrol("watcher", "it_ops", UserRole.observer)
    exercise_id = active_exercise.id
    base = f"/api/exercises/{exercise_id}"

    def auth(token):
        return {"Authorization": f"Bearer {token}"}

    created = await client.post(
        f"{base}/injects", headers=auth(facilitator_token),
        json={"title": "All teams", "content": "State the next step."},
    )
    assert created.status_code == 201
    inject_id = created.json()["id"]
    released = await client.post(
        f"{base}/injects/{inject_id}/release", headers=auth(facilitator_token)
    )
    assert released.status_code == 200

    async with (
        aconnect_ws(_ws_url(exercise_id, teammate), client) as same_ws,
        aconnect_ws(_ws_url(exercise_id, legal), client) as other_ws,
        aconnect_ws(_ws_url(exercise_id, observer), client) as observer_ws,
        aconnect_ws(_ws_url(exercise_id, facilitator_token), client) as facilitator_ws,
    ):
        for token, ws, expected_state in [
            (participant_token, same_ws, "released"), (legal, other_ws, "resolved")
        ]:
            result = await client.post(
                f"{base}/responses", headers=auth(token),
                json={"inject_id": inject_id, "content": "Private team answer"},
            )
            assert result.status_code == 201
            frame = await asyncio.wait_for(facilitator_ws.receive_json(), timeout=5)
            assert frame["type"] == "response_submitted"
            assert frame["payload"]["inject_state"] == expected_state
            frame = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert frame["type"] == "brief_resolved"
            assert frame["payload"] == {"inject_id": inject_id}
            if token == participant_token:
                # Reload while the shared inject is still globally released.
                assert (await client.get(f"{base}/responses", headers=auth(teammate))).json() == []
                for viewer, state in [(teammate, "resolved"), (legal, "released")]:
                    snapshot = await client.get(f"{base}/progression", headers=auth(viewer))
                    rows = snapshot.json()["resolutions"]
                    assert [(r["inject_id"], r["state"]) for r in rows] == [(inject_id, state)]

        # A following committed event is a deterministic queue boundary: each
        # participant gets one notification, the observer gets neither.
        pause = await client.post(f"{base}/pause", headers=auth(facilitator_token))
        assert pause.status_code == 200
        for ws in (same_ws, other_ws, observer_ws, facilitator_ws):
            frame = await asyncio.wait_for(ws.receive_json(), timeout=5)
            assert frame["type"] == "exercise_state_change"
