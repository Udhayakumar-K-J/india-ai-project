from uuid import uuid4

from fastapi import APIRouter, Request

from .auth import User, issue
from .errors import Problem
from .models import ActorsIn, ActorsOut

router = APIRouter(tags=["Actors"])


async def provision(data, state):
    result = {}
    people = []
    slots = []
    positions = []
    for role, n in [
        ("rider", data.riders),
        ("restaurant", data.restaurants),
        ("customer", data.customers),
    ]:
        result[role + "s"] = []
        for _ in range(n):
            uid = uuid4()
            p = data.near
            people.append(
                (
                    uid,
                    role,
                    p.lat if role == "restaurant" else None,
                    p.lng if role == "restaurant" else None,
                )
            )
            item = {"id": uid, "token": issue(state.cfg, uid, role)}
            if role == "rider":
                item["capacity"] = data.rider_capacity
                slots.extend((uid, i + 1) for i in range(data.rider_capacity))
                positions.append((uid, p.lat, p.lng))
            result[role + "s"].append(item)
    async with state.pool.connection() as conn, conn.cursor() as cur:
        await cur.executemany("INSERT INTO actors(id,role,lat,lng) VALUES (%s,%s,%s,%s)", people)
        if slots:
            await cur.executemany("INSERT INTO slots VALUES (%s,%s)", slots)
            await cur.executemany(
                "INSERT INTO locations(rider_id,lat,lng) VALUES (%s,%s,%s)", positions
            )
    return result


@router.post("/eval/actors", response_model=ActorsOut)
async def eval_actors(data: ActorsIn, request: Request):
    """Provision test users at the given coordinates. Requires ENABLE_EVAL=true."""
    state = request.app.state
    if not state.cfg.enable_eval:
        raise Problem(404, "not_found", "Evaluation endpoint is disabled")
    state.limiter.check(("eval", request.client.host if request.client else "-"), 60, 1)
    return await provision(data, state)


@router.post("/admin/actors", response_model=ActorsOut)
async def admin_actors(data: ActorsIn, request: Request, user: User):
    user.require("admin")
    return await provision(data, request.app.state)
