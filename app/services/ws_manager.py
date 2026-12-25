import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import WebSocket

logger = logging.getLogger("iceberg_ttx.ws")

# Bound every per-socket send/close so one stalled client (TCP backpressure from a
# suspended tab, dead NAT path, or locked phone — send_json/close blocks and never
# raises) can't block the fan-out, and thus the committing request and the timer
# worker, or wedge the prune loop (#252). A socket that doesn't drain within the
# timeout is treated as dead and pruned, exactly like a send exception.
_SEND_TIMEOUT = 5.0
_CLOSE_TIMEOUT = 5.0


@dataclass
class Connection:
    ws: WebSocket
    user_id: int
    role: str
    group_id: str | None
    last_ping: datetime


class ConnectionManager:
    def __init__(self) -> None:
        # exercise_id -> live connections
        self._rooms: dict[int, list[Connection]] = {}

    async def connect(
        self,
        ws: WebSocket,
        exercise_id: int,
        user_id: int,
        role: str,
        group_id: str | None,
    ) -> None:
        await ws.accept()
        self._rooms.setdefault(exercise_id, []).append(
            Connection(
                ws=ws,
                user_id=user_id,
                role=role,
                group_id=group_id,
                last_ping=datetime.now(UTC),
            )
        )

    def disconnect(self, ws: WebSocket, exercise_id: int) -> None:
        conns = self._rooms.get(exercise_id)
        if conns is None:
            return
        remaining = [c for c in conns if c.ws is not ws]
        if remaining:
            self._rooms[exercise_id] = remaining
        else:
            # Drop the emptied room instead of leaving a dead key behind (#252).
            del self._rooms[exercise_id]

    async def reconnect_all(self) -> None:
        """Ask local clients to reconnect after a gap in the event subscription."""
        # Detach before awaiting. A replacement socket joining during a slow close
        # belongs to the restored subscription and must stay in its room.
        sockets = {id(c.ws): c.ws for room in self._rooms.values() for c in room}
        self._rooms.clear()
        await asyncio.gather(*(self._safe_close(ws, code=1012) for ws in sockets.values()))

    async def close_user_connections(self, user_id: int, code: int = 4003) -> None:
        """Close every live socket for a user after authorization changes.

        Remove the connections from all room indexes before sending close frames,
        so concurrent broadcasters cannot continue treating a downgraded user's
        cached WebSocket role as authoritative.
        """
        targets: dict[int, Connection] = {}
        for exercise_id in list(self._rooms):
            conns = self._rooms[exercise_id]
            for connection in conns:
                if connection.user_id == user_id:
                    targets[id(connection.ws)] = connection
            remaining = [c for c in conns if c.user_id != user_id]
            if remaining:
                self._rooms[exercise_id] = remaining
            else:
                del self._rooms[exercise_id]

        # Bounded + concurrent so a wedged close can't stall the others (#252).
        if targets:
            await asyncio.gather(
                *(self._safe_close(c.ws, code=code) for c in targets.values())
            )

    def ping(self, ws: WebSocket, exercise_id: int) -> None:
        for c in self._rooms.get(exercise_id, []):
            if c.ws is ws:
                c.last_ping = datetime.now(UTC)
                return

    def refresh_authorization(
        self, ws: WebSocket, exercise_id: int, *, role: str, group_id: str | None
    ) -> None:
        """Replace the connection's authorization snapshot after a heartbeat check."""
        for connection in self._rooms.get(exercise_id, []):
            if connection.ws is ws:
                connection.role = role
                connection.group_id = group_id
                return

    def _matching(
        self, exercise_id: int, predicate: Callable[[Connection], bool]
    ) -> list[Connection]:
        """Connections satisfying `predicate`, de-duplicated by socket identity."""
        seen: set[int] = set()
        out: list[Connection] = []
        for c in self._rooms.get(exercise_id, []):
            if not predicate(c) or id(c.ws) in seen:
                continue
            seen.add(id(c.ws))
            out.append(c)
        return out

    async def send_matching(
        self, exercise_id: int, predicate: Callable[[Connection], bool], message: dict
    ) -> None:
        """Send once per socket matching the projection's visibility rule."""
        await self._send_to_many(self._matching(exercise_id, predicate), message)

    async def broadcast_to_exercise(
        self, exercise_id: int, message: dict, facilitator_message: dict | None = None
    ) -> None:
        conns = self._rooms.get(exercise_id, [])
        if facilitator_message is None:
            await self._send_to_many(conns, message)
            return
        # Facilitators get their own frame (e.g. the topology-bearing inject_released,
        # #266); everyone else gets the redacted `message`.
        facilitators = [c for c in conns if c.role == "facilitator"]
        others = [c for c in conns if c.role != "facilitator"]
        await self._send_to_many(others, message)
        await self._send_to_many(facilitators, facilitator_message)

    async def broadcast_to_groups(
        self,
        exercise_id: int,
        group_ids: list[str],
        message: dict,
        facilitator_message: dict | None = None,
    ) -> None:
        # Facilitators and observers have global read-visibility of injects/comments
        # (see is_inject_visible_to_user), so they receive group-scoped pushes too —
        # otherwise observers see a group-targeted inject on load but miss its live
        # inject_released frame (#38).
        conns = [
            c
            for c in self._rooms.get(exercise_id, [])
            if c.group_id in group_ids or c.role in ("facilitator", "observer")
        ]
        if facilitator_message is None:
            await self._send_to_many(conns, message)
            return
        # Facilitators get the full frame; participants-in-group AND observers get the
        # redacted `message` — observers keep their group-scoped push (#38) without the
        # branch topology (#266).
        facilitators = [c for c in conns if c.role == "facilitator"]
        others = [c for c in conns if c.role != "facilitator"]
        await self._send_to_many(others, message)
        await self._send_to_many(facilitators, facilitator_message)

    async def send_to_participant_group(
        self, exercise_id: int, group_id: str | None, message: dict
    ) -> None:
        # None is the unassigned context, never a wildcard. Unlike inject releases,
        # a team's completion notice does not go to observers or facilitators.
        conns = self._matching(
            exercise_id, lambda c: c.role == "participant" and c.group_id == group_id
        )
        await self._send_to_many(conns, message)

    async def send_to_facilitators(self, exercise_id: int, message: dict) -> None:
        conns = self._matching(exercise_id, lambda c: c.role == "facilitator")
        await self._send_to_many(conns, message)

    async def send_to_facilitators_and_user(
        self, exercise_id: int, user_id: int | None, message: dict
    ) -> None:
        conns = self._matching(
            exercise_id, lambda c: c.role == "facilitator" or c.user_id == user_id
        )
        await self._send_to_many(conns, message)

    async def send_to_facilitators_user_and_groups(
        self,
        exercise_id: int,
        user_id: int | None,
        group_ids: list[str],
        message: dict,
    ) -> None:
        conns = self._matching(
            exercise_id,
            lambda c: (
                c.role == "facilitator"
                or c.user_id == user_id
                or c.group_id in group_ids
            ),
        )
        await self._send_to_many(conns, message)

    async def _safe_close(self, ws: WebSocket, code: int | None = None) -> None:
        """Close a socket, bounded by _CLOSE_TIMEOUT so a wedged close can't hang the
        caller (prune loop / auth-change close). Best-effort — a dead socket is fine."""
        try:
            closer = ws.close(code=code) if code is not None else ws.close()
            await asyncio.wait_for(closer, timeout=_CLOSE_TIMEOUT)
        except Exception:  # nosec B110 - best-effort, timeout-bounded close
            pass

    def _drop(self, dead: list[Connection]) -> None:
        """Remove dead connections from every room (by socket identity) and drop any
        room that becomes empty (#252). Synchronous, so it's atomic w.r.t. the loop."""
        dead_ids = {id(c.ws) for c in dead}
        for exercise_id in list(self._rooms):
            kept = [c for c in self._rooms[exercise_id] if id(c.ws) not in dead_ids]
            if kept:
                self._rooms[exercise_id] = kept
            else:
                del self._rooms[exercise_id]

    async def _send_to_many(self, conns: list[Connection], message: dict) -> None:
        # Fan out concurrently, each send bounded by _SEND_TIMEOUT: a stalled client
        # (never drains, never raises) is cancelled at the timeout and pruned instead
        # of blocking every other recipient and the awaiting request/worker (#252).
        # Rooms are tens of sockets, so gather-all needs no semaphore.
        if not conns:
            return

        async def _send(c: Connection) -> Connection | None:
            try:
                await asyncio.wait_for(c.ws.send_json(message), timeout=_SEND_TIMEOUT)
                return None
            except Exception:
                # Errored or stalled past the timeout — mark dead. (CancelledError is
                # BaseException, so shutdown cancellation still propagates.)
                return c

        results = await asyncio.gather(*(_send(c) for c in conns))
        dead = [c for c in results if c is not None]
        if dead:
            # Remove first (so a concurrent broadcast won't treat them as live), then
            # close. A timed-out socket is still OPEN — dropping it without closing
            # leaves a zombie whose receive loop keeps answering pings (the client
            # believes it's healthy) while it silently misses every future broadcast
            # and is unreachable by prune. Closing makes its handler exit so the client
            # reconnects and resyncs. Bounded + concurrent so a wedged close can't hang
            # the fan-out (#252).
            self._drop(dead)
            await asyncio.gather(*(self._safe_close(c.ws) for c in dead))

    async def prune_stale(self, max_idle_seconds: int = 90) -> None:
        """Close and remove connections that haven't pinged recently.

        Remove-then-close (like close_user_connections) so a stale socket is no longer
        treated as authoritative mid-broadcast, and close concurrently with a bounded
        timeout so a wedged close can't stall pruning — which would otherwise stop the
        heartbeat loop for good (#252)."""
        now = datetime.now(UTC)
        stale: list[Connection] = []
        for exercise_id in list(self._rooms):
            conns = self._rooms[exercise_id]
            live: list[Connection] = []
            for c in conns:
                if (now - c.last_ping).total_seconds() > max_idle_seconds:
                    stale.append(c)
                else:
                    live.append(c)
            if live:
                self._rooms[exercise_id] = live
            else:
                del self._rooms[exercise_id]
        if stale:
            await asyncio.gather(*(self._safe_close(c.ws) for c in stale))


manager = ConnectionManager()


async def heartbeat_task() -> None:
    """Background task: prune stale connections every 30 s."""
    while True:
        await asyncio.sleep(30)
        try:
            await manager.prune_stale()
        except Exception:
            # A prune failure must never kill the loop (#252). CancelledError is
            # BaseException, so the lifespan's task.cancel() still stops shutdown.
            logger.exception("heartbeat prune_stale failed; continuing")
