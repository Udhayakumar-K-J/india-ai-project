import asyncio
import logging
import time
from collections import defaultdict
from uuid import UUID

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from psycopg import AsyncConnection

from .auth import User
from .db import one
from .errors import Problem
from .models import OrderOut
from .routing import LOADS, itinerary

log = logging.getLogger(__name__)
router = APIRouter(tags=["Tracking"])

SNAPSHOT = f"""
    SELECT o.*, CASE WHEN f.state='ASSIGNED' THEN ({LOADS}) END AS loads,
           o.paid_at IS NOT NULL AS paid, a.lat AS plat,a.lng AS plng,
           f.rider_id, f.accepted_at, l.lat,l.lng,l.seen_at,
           l.seen_at>statement_timestamp()-make_interval(secs=>%s) AS online,
           statement_timestamp() AS db_now,
           greatest(o.changed_at, o.paid_at, f.accepted_at, l.seen_at) AS updated_at
    FROM orders o JOIN actors a ON a.id=o.restaurant_id
    LEFT JOIN offers f ON f.order_id=o.id AND f.state IN ('ASSIGNED','COMPLETED')
    LEFT JOIN locations l ON l.rider_id=f.rider_id AND f.state='ASSIGNED'
"""


def project(row):
    pickup = {"lat": row["plat"], "lng": row["plng"]}
    drop = {"lat": row["drop_lat"], "lng": row["drop_lng"]}
    loc = None
    eta = 0 if row["status"] == "DELIVERED" else None
    if row["seen_at"]:
        loc = {k: row[k] for k in ("lat", "lng", "seen_at", "online")}
        if loc["online"]:
            eta = next(
                (
                    stop.eta_seconds
                    for stop in itinerary(row)
                    if stop.action == "dropoff" and stop.order_id == row["id"]
                ),
                None,
            )
    return OrderOut(**row, pickup=pickup, dropoff=drop, rider_location=loc, eta_seconds=eta)


async def authorized_row(conn, cfg, oid, user):
    row = await one(conn, SNAPSHOT + " WHERE o.id=%s", (cfg.offline_seconds, oid))
    if not row:
        raise Problem(404, "not_found", "Order not found")
    allowed = {
        "restaurant": row["restaurant_id"],
        "customer": row["customer_id"],
        "rider": row["rider_id"],
    }
    if user.role != "admin" and user.id != allowed.get(user.role):
        raise Problem(403, "forbidden", "You do not have access to this order")
    return row


async def snapshot(state, oid, user):
    async with state.pool.connection() as conn:
        return project(await authorized_row(conn, state.cfg, oid, user))


class Hub:
    """One PG listener per API process. Slow consumers coalesce to the newest state."""

    def __init__(self):
        self.listeners = defaultdict(set)
        self.ready = asyncio.Event()

    def subscribe(self, key):
        event = asyncio.Event()
        self.listeners[key].add(event)
        return event

    def unsubscribe(self, key, event):
        self.listeners[key].discard(event)
        if not self.listeners[key]:
            del self.listeners[key]

    async def listen(self, dsn):
        while True:
            try:
                async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
                    await conn.execute("LISTEN tracking")
                    self.ready.set()
                    for group in self.listeners.values():
                        for event in group:
                            event.set()
                    async for message in conn.notifies():
                        for event in self.listeners.get(message.payload, ()):
                            event.set()
            except Exception:
                self.ready.clear()
                log.exception("Tracking listener disconnected, reconnecting")
                await asyncio.sleep(1)


@router.get(
    "/orders/{id}/track",
    response_class=StreamingResponse,
    responses={
        200: {
            "description": "Initial order snapshot, then changes and heartbeats",
            "content": {"text/event-stream": {"schema": {"type": "string"}}},
        }
    },
)
async def track(id: UUID, request: Request, user: User):
    """Bearer-authenticated SSE. Each data field is a complete OrderOut JSON object."""
    user.require("customer", "admin")
    state = request.app.state
    await snapshot(state, id, user)  # reject unauthorized requests before sending HTTP 200

    async def events():
        key = str(id)
        changed = state.hub.subscribe(key)
        last = None
        try:
            while time.time() < user.expires:
                changed.clear()
                current = await snapshot(state, id, user)
                data = current.model_dump_json()
                if data != last:
                    yield f"data: {data}\n\n"
                    last = data
                else:
                    yield ": heartbeat\n\n"
                if current.status in ("CANCELLED", "DELIVERED"):
                    break
                try:
                    await asyncio.wait_for(
                        changed.wait(), min(10, max(0, user.expires - time.time()))
                    )
                except TimeoutError:
                    pass
        finally:
            state.hub.unsubscribe(key, changed)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
