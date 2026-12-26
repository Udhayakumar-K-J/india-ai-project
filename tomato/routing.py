"""Optimize a pair of deliveries subject to pickup-before-dropoff precedence."""

import math
from itertools import permutations
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from .models import Point

# Correlated with f (the assigned offer) in tracking snapshots.
LOADS = """
    SELECT jsonb_agg(jsonb_build_object(
           'id',other.id,'status',other.status,
           'pickup',jsonb_build_object('lat',shop.lat,'lng',shop.lng),
           'dropoff',jsonb_build_object('lat',other.drop_lat,'lng',other.drop_lng))
           ORDER BY x.accepted_at,x.id)
    FROM offers x JOIN orders other ON other.id=x.order_id
    JOIN actors shop ON shop.id=other.restaurant_id
    WHERE x.rider_id=f.rider_id AND x.state='ASSIGNED'
"""


class Stop(BaseModel):
    order_id: UUID
    action: Literal["pickup", "dropoff"]
    location: Point
    eta_seconds: int | None


class Route(BaseModel):
    stops: list[Stop]


def distance(a, b):
    p, q = math.radians(a["lat"]), math.radians(b["lat"])
    d = math.radians(b["lng"] - a["lng"])
    h = math.sin((p - q) / 2) ** 2 + math.cos(p) * math.cos(q) * math.sin(d / 2) ** 2
    return 12742000 * math.asin(math.sqrt(min(1, h)))


def valid(steps):
    needs_pickup = {oid for oid, action in steps if action == "pickup"}
    for oid, action in steps:
        if action == "pickup":
            needs_pickup.remove(oid)
        elif oid in needs_pickup:
            return False
    return True


def best_path(origin, locations, num_orders):
    def total(steps):
        metres = 0
        position = origin
        for step in steps:
            metres += distance(position, locations[step])
            position = locations[step]
        return metres

    if num_orders <= 2:
        return min((p for p in permutations(locations) if valid(p)), key=total)
    # Bound the work for larger capacities. Choose the nearest legal stop next.
    remaining = list(locations)
    path = []
    position = origin
    while remaining:
        legal = [s for s in remaining if s[1] == "pickup" or (s[0], "pickup") not in remaining]
        step = min(legal, key=lambda s: distance(position, locations[s]))
        remaining.remove(step)
        path.append(step)
        position = locations[step]
    return path


def itinerary(row):
    loads = row["loads"] or []
    points = {}
    for order in loads:
        if order["status"] == "READY":
            points[order["id"], "pickup"] = order["pickup"]
        points[order["id"], "dropoff"] = order["dropoff"]
    stops = []
    position = row
    seconds = 0.0
    for step in best_path(position, points, len(loads)):
        # Road factor 1.25, nominal 20 km/h, one minute per pickup.
        seconds += distance(position, points[step]) * 1.25 / (20 / 3.6)
        if step[1] == "pickup":
            seconds += 60
        stops.append(
            Stop(
                order_id=step[0],
                action=step[1],
                location=points[step],
                eta_seconds=max(1, math.ceil(seconds)) if row["online"] else None,
            )
        )
        position = points[step]
    return stops
