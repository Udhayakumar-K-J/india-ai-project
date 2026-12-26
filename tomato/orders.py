import hashlib
import json
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Request, Response
from psycopg.types.json import Jsonb

from .auth import User
from .db import notify_route, one, record
from .errors import Problem
from .models import OrderIn, OrderOut, Transition
from .tracking import authorized_row, project, snapshot

router = APIRouter(tags=["Orders"])
NEXT = {"PLACED": "ACCEPTED", "ACCEPTED": "READY", "READY": "PICKED_UP", "PICKED_UP": "DELIVERED"}


@router.post(
    "/orders",
    response_model=OrderOut,
    status_code=201,
    responses={200: {"model": OrderOut, "description": "Idempotent replay"}},
)
async def create_order(
    data: OrderIn,
    request: Request,
    response: Response,
    user: User,
    key: Annotated[
        str, Header(alias="Idempotency-Key", min_length=1, max_length=180, pattern=r"^[!-~]+$")
    ],
):
    """Create once per customer and key. Reusing a key with different contents gives 409."""
    user.require("customer")
    if data.customer_id and data.customer_id != user.id:
        raise Problem(403, "forbidden", "Customer identity mismatch")
    body = data.model_dump(mode="json", exclude={"customer_id"})
    digest = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
    state = request.app.state
    async with state.pool.connection() as conn:
        if not await one(
            conn, "SELECT id FROM actors WHERE id=%s AND role='restaurant'", (data.restaurant_id,)
        ):
            raise Problem(404, "not_found", "Restaurant not found")
        row = await one(
            conn,
            """INSERT INTO orders(id,customer_id,restaurant_id,idem_key,request_hash,
            total,items,drop_lat,drop_lng) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (customer_id,idem_key) DO NOTHING RETURNING id""",
            (
                uuid4(),
                user.id,
                data.restaurant_id,
                key,
                digest,
                data.total,
                Jsonb(body["items"]),
                data.dropoff.lat,
                data.dropoff.lng,
            ),
        )
        if row:
            await record(conn, row["id"], "PLACED", user.id)
        else:
            row = await one(
                conn,
                "SELECT id,request_hash FROM orders WHERE customer_id=%s AND idem_key=%s",
                (user.id, key),
            )
            if row["request_hash"] != digest:
                raise Problem(409, "idempotency_conflict", "Key already used for a different order")
            response.status_code = 200
        return project(await authorized_row(conn, state.cfg, row["id"], user))


@router.get("/orders/{id}", response_model=OrderOut)
async def get_order(id: UUID, request: Request, user: User):
    return await snapshot(request.app.state, id, user)


def check_transition(row, user, target):
    current = row["status"]
    if target == "CANCELLED":
        user.require("customer", "restaurant", "admin")
        valid = current in ("PLACED", "ACCEPTED") or (
            current == "READY" and user.role != "customer"
        )
    else:
        if target in ("ACCEPTED", "READY"):
            user.require("restaurant", "admin")
        elif target in ("PICKED_UP", "DELIVERED"):
            user.require("rider", "admin")
        valid = NEXT.get(current) == target
    if not valid:
        raise Problem(409, "invalid_transition", f"Cannot move from {current} to {target}")
    if target == "ACCEPTED" and not row["paid"]:
        raise Problem(409, "payment_required", "Awaiting a successful payment")
    if target == "PICKED_UP" and not row["rider_id"]:
        raise Problem(409, "unassigned", "A rider must accept the offer before pickup")


@router.post("/orders/{id}/status", response_model=OrderOut)
async def change_status(id: UUID, data: Transition, request: Request, user: User):
    """Restaurant accepts paid orders and marks ready. Assigned rider picks up and delivers."""
    state = request.app.state
    target = data.status
    async with state.pool.connection() as conn:
        await one(conn, "SELECT id FROM orders WHERE id=%s FOR UPDATE", (id,))
        row = await authorized_row(conn, state.cfg, id, user)
        check_transition(row, user, target)
        await conn.execute(
            "UPDATE orders SET status=%s,changed_at=clock_timestamp() WHERE id=%s", (target, id)
        )
        if target == "READY":
            await conn.execute("INSERT INTO jobs(order_id) VALUES (%s)", (id,))
        elif target in ("DELIVERED", "CANCELLED"):
            await conn.execute("DELETE FROM jobs WHERE order_id=%s", (id,))
            await conn.execute(
                """UPDATE offers SET state=%s WHERE order_id=%s
                                  AND state IN ('OPEN','ASSIGNED')""",
                ("COMPLETED" if target == "DELIVERED" else "CANCELLED", id),
            )
        await record(conn, id, target, user.id)
        if row["rider_id"]:
            await notify_route(conn, row["rider_id"])
        result = project(await authorized_row(conn, state.cfg, id, user))
    if target in ("READY", "DELIVERED", "CANCELLED"):
        state.wakeup.set()
    return result
