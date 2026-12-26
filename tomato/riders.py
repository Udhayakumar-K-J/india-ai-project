from uuid import UUID

from fastapi import APIRouter, Request

from .auth import User
from .db import all_rows, notify_route, one, record
from .errors import Problem
from .models import Location, Offers, OrderOut, Point
from .routing import LOADS, Route, itinerary
from .tracking import authorized_row, project

router = APIRouter(tags=["Riders"])


@router.post("/riders/{id}/location", response_model=Location)
async def ping(id: UUID, data: Point, request: Request, user: User):
    """Update the latest GPS fix. Freshness is measured by the database clock."""
    user.own_rider(id)
    state = request.app.state
    state.limiter.check(("gps", id), 30, 4)
    async with state.pool.connection() as conn:
        row = await one(
            conn,
            """INSERT INTO locations(rider_id,lat,lng) VALUES (%s,%s,%s)
                   ON CONFLICT (rider_id) DO UPDATE SET lat=excluded.lat,lng=excluded.lng,
                   seen_at=clock_timestamp() RETURNING lat,lng,seen_at,true AS online""",
            (id, data.lat, data.lng),
        )
        await notify_route(conn, id)
    return row


@router.get("/riders/{id}/offers", response_model=Offers)
async def offers(id: UUID, request: Request, user: User):
    user.own_rider(id)
    async with request.app.state.pool.connection() as conn:
        rows = await all_rows(
            conn,
            """SELECT id AS offer_id,order_id,expires_at,distance_m
             FROM offers WHERE rider_id=%s AND state='OPEN' AND expires_at>statement_timestamp()
             ORDER BY issued_at""",
            (id,),
        )
        return {"offers": rows}


@router.post("/riders/{id}/offers/{offerId}/accept", response_model=OrderOut)
async def accept(id: UUID, offerId: UUID, request: Request, user: User):
    """Confirm a reserved slot. A late or repeated acceptance returns 409."""
    user.own_rider(id)
    state = request.app.state
    async with state.pool.connection() as conn:
        order = await one(
            conn,
            """SELECT o.id,o.status FROM orders o JOIN offers f ON f.order_id=o.id
                        WHERE f.id=%s AND f.rider_id=%s FOR UPDATE OF o""",
            (offerId, id),
        )
        if not order:
            raise Problem(404, "not_found", "Offer not found for this rider")
        oid = order["id"]
        if order["status"] != "READY":
            raise Problem(409, "offer_closed", "Order is no longer ready for assignment")
        # Check time after waiting for the order lock. Expiry is enforced even
        # when the queue worker is stopped or hasn't reaped this offer yet.
        accepted = await one(
            conn,
            """UPDATE offers SET state='ASSIGNED',accepted_at=clock_timestamp()
             WHERE id=%s AND state='OPEN' AND expires_at>clock_timestamp()
             AND EXISTS(SELECT 1 FROM locations WHERE rider_id=%s AND
                           seen_at>clock_timestamp()-make_interval(secs=>%s)) RETURNING id""",
            (offerId, id, state.cfg.offline_seconds),
        )
        if not accepted:
            raise Problem(409, "offer_closed", "Offer expired, already used or rider offline")
        await conn.execute("DELETE FROM jobs WHERE order_id=%s", (oid,))
        await record(conn, oid, "ASSIGNED", id)
        await notify_route(conn, id)
        return project(await authorized_row(conn, state.cfg, oid, user))


@router.get("/riders/{id}/route", response_model=Route)
async def route(id: UUID, request: Request, user: User):
    """Get this rider's proposed itinerary for all their assigned orders."""
    user.own_rider(id)
    state = request.app.state
    async with state.pool.connection() as conn:
        row = await one(
            conn,
            f"""SELECT f.lat,f.lng,
          f.seen_at>statement_timestamp()-make_interval(secs=>%s) AS online,
          ({LOADS}) AS loads FROM locations f WHERE f.rider_id=%s""",
            (state.cfg.offline_seconds, id),
        )
    return Route(stops=itinerary(row) if row else [])
