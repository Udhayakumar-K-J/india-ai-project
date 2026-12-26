"""A durable scheduled queue. Workers never hold a transaction while sleeping."""

import asyncio
import logging
import math
from uuid import uuid4

from .db import one, record

log = logging.getLogger(__name__)

# SKIP LOCKED reserves an actual capacity slot, never a moving GPS row.
# An untried rider wins over an expired one. When everyone has timed out,
# retry in least-recently-offered order, with a fresh offer ID and deadline.
CANDIDATE = """
    SELECT s.rider_id,s.slot, metres(l.lat,l.lng,%(lat)s,%(lng)s) AS distance,
           prior.last_try
      FROM locations l
      JOIN slots s ON s.rider_id=l.rider_id
      LEFT JOIN LATERAL (
        SELECT max(issued_at) AS last_try FROM offers
         WHERE order_id=%(oid)s AND rider_id=s.rider_id
      ) prior ON true
     WHERE l.seen_at > statement_timestamp() - make_interval(secs => %(ttl)s)
       AND point(l.lng,l.lat) <@ box(point(%(west)s,%(south)s),point(%(east)s,%(north)s))
       AND metres(l.lat,l.lng,%(lat)s,%(lng)s) <= %(radius)s
       AND NOT EXISTS (
           SELECT 1 FROM offers f WHERE f.rider_id=s.rider_id AND f.slot=s.slot
             AND f.state IN ('OPEN','ASSIGNED'))
     ORDER BY prior.last_try ASC NULLS FIRST,distance,s.rider_id,s.slot
     LIMIT 1 FOR UPDATE OF s SKIP LOCKED
"""


def bounds(lat, lng, radius):
    angle = radius / 6371000
    dy = math.degrees(angle)
    south, north = lat - dy, lat + dy
    west, east = -180.0, 180.0
    if south > -90 and north < 90:
        dx = math.degrees(math.asin(min(1.0, math.sin(angle) / math.cos(math.radians(lat)))))
        if lng - dx >= -180 and lng + dx <= 180:
            west, east = lng - dx, lng + dx
    return {"west": west, "east": east, "south": south, "north": north}


async def dispatch_one(pool, cfg):
    async with pool.connection() as conn:
        # Lock order first, matching the HTTP mutation paths. A stale job cannot
        # resurrect a cancelled or already assigned order.
        job = await one(
            conn,
            """
            SELECT o.id,o.status,a.lat,a.lng
              FROM jobs j JOIN orders o ON o.id=j.order_id
              JOIN actors a ON a.id=o.restaurant_id
             WHERE j.run_at<=statement_timestamp()
             ORDER BY j.run_at,j.order_id LIMIT 1 FOR UPDATE OF o SKIP LOCKED
        """,
        )
        if not job:
            return False
        oid = job["id"]
        due = await one(
            conn,
            """SELECT attempts FROM jobs
                      WHERE order_id=%s AND run_at<=clock_timestamp() FOR UPDATE""",
            (oid,),
        )
        if not due:
            return True
        if job["status"] != "READY":
            await conn.execute("DELETE FROM jobs WHERE order_id=%s", (oid,))
            return True
        expired = await one(
            conn,
            """UPDATE offers SET state='EXPIRED'
               WHERE order_id=%s AND state='OPEN' AND expires_at<=clock_timestamp()
               RETURNING id""",
            (oid,),
        )
        if expired:
            await record(conn, oid, "OFFER_EXPIRED")
        # Surge policy widens only the search radius, never the capacity or freshness limit.
        surge = await one(
            conn,
            """SELECT EXISTS(SELECT 1 FROM jobs
                WHERE run_at<=statement_timestamp() OFFSET 19) AS busy""",
        )
        radius = cfg.surge_radius_m if surge["busy"] else cfg.radius_m
        lat, lng = job["lat"], job["lng"]
        candidate = await one(
            conn,
            CANDIDATE,
            {
                "lat": lat,
                "lng": lng,
                "radius": radius,
                "oid": oid,
                "ttl": cfg.offline_seconds,
                **bounds(lat, lng, radius),
            },
        )
        offer = None
        if candidate:
            # A transaction committing between candidate snapshot and slot lock can
            # still collide with a partial unique index. Retry that job quickly.
            offer = await one(
                conn,
                """INSERT INTO offers
                (id,order_id,rider_id,slot,distance_m,radius_m,expires_at)
                VALUES (%s,%s,%s,%s,%s,%s,clock_timestamp()+make_interval(secs=>%s))
                ON CONFLICT DO NOTHING RETURNING expires_at""",
                (
                    uuid4(),
                    oid,
                    candidate["rider_id"],
                    candidate["slot"],
                    round(candidate["distance"]),
                    radius,
                    cfg.offer_seconds,
                ),
            )
        if offer:
            await conn.execute(
                "UPDATE jobs SET run_at=%s,attempts=0 WHERE order_id=%s", (offer["expires_at"], oid)
            )
            await record(conn, oid, "OFFERED")
        else:
            seconds = 0.05 if candidate else min(2, 0.25 * (1 + due["attempts"]))
            await conn.execute(
                """UPDATE jobs SET attempts=attempts+1,
                                run_at=clock_timestamp()+make_interval(secs=>%s)
                                WHERE order_id=%s""",
                (seconds, oid),
            )
        return True


async def worker(pool, cfg, wakeup):
    while True:
        try:
            wakeup.clear()
            if not await dispatch_one(pool, cfg):
                try:
                    await asyncio.wait_for(wakeup.wait(), 0.20)
                except TimeoutError:
                    pass
        except Exception:
            log.exception("Dispatch transaction rolled back, retrying")
            await asyncio.sleep(0.5)
