"""Each integration test runs in a unique PostgreSQL schema and drops only that schema."""

import asyncio
import json
import os
import socket
from uuid import uuid4

import httpx
import psycopg
import pytest
import uvicorn
from psycopg import sql
from psycopg.conninfo import make_conninfo

from scripts.simulate import auth, sign
from tomato.auth import issue
from tomato.config import Settings
from tomato.dispatch import dispatch_one
from tomato.main import create_app


class Scenario:
    def __init__(self, app, client):
        self.state = app.state
        self.client = client
        self.point = {"lat": 13.05, "lng": 80.21}
        self.drop = {"lat": 13.06, "lng": 80.23}

    async def actors(self, n=1, capacity=2):
        res = await self.client.post(
            "/api/eval/actors",
            json={
                "riders": n,
                "customers": 2,
                "restaurants": 2,
                "rider_capacity": capacity,
                "near": self.point,
            },
        )
        data = res.raise_for_status().json()
        assert set(data) == {"customers", "restaurants", "riders"}
        self.c, self.c2 = data["customers"]
        self.t, self.t2 = data["restaurants"]
        self.riders = data["riders"]
        self.r = self.riders[0] if n else None
        uid = uuid4()
        async with self.state.pool.connection() as conn:
            await conn.execute("INSERT INTO actors(id,role) VALUES (%s,'admin')", (uid,))
        self.admin = {"id": str(uid), "token": issue(self.state.cfg, uid, "admin")}

    def payload(self):
        return {
            "restaurant_id": self.t["id"],
            "dropoff": self.drop,
            "items": [{"name": "Tomato soup", "quantity": 2, "unit_price": 6500}],
        }

    async def create(self, key=None, who=None, body=None):
        return await self.client.post(
            "/api/orders",
            headers={**auth(who or self.c), "Idempotency-Key": key or uuid4().hex},
            json=body or self.payload(),
        )

    def payment(self, oid, amount=13000, event=None):
        return json.dumps(
            {
                "id": event or uuid4().hex,
                "type": "payment.succeeded",
                "data": {"order_id": oid, "amount": amount},
            },
            indent=2,
        ).encode()

    async def pay(self, body, headers=None):
        return await self.client.post(
            "/api/payments/webhook",
            content=body,
            headers=headers or sign(body, self.state.cfg.webhook_secret),
        )

    async def status(self, oid, status, who=None):
        return await self.client.post(
            f"/api/orders/{oid}/status", json={"status": status}, headers=auth(who or self.t)
        )

    async def get(self, oid, who=None):
        return await self.client.get(f"/api/orders/{oid}", headers=auth(who or self.c))

    async def ready(self):
        oid = (await self.create()).raise_for_status().json()["id"]
        (await self.pay(self.payment(oid))).raise_for_status()
        for step in ("ACCEPTED", "READY"):
            (await self.status(oid, step)).raise_for_status()
        return oid

    async def ping(self, rider, lat, lng):
        return await self.client.post(
            f"/api/riders/{rider['id']}/location",
            headers=auth(rider),
            json={"lat": lat, "lng": lng},
        )

    async def offers(self, rider=None):
        rider = rider or self.r
        res = await self.client.get(f"/api/riders/{rider['id']}/offers", headers=auth(rider))
        return res.raise_for_status().json()["offers"]

    async def take(self, f, rider=None):
        rider = rider or self.r
        return await self.client.post(
            f"/api/riders/{rider['id']}/offers/{f['offer_id']}/accept", headers=auth(rider)
        )

    async def dispatch(self):
        return await dispatch_one(self.state.pool, self.state.cfg)

    async def sql(self, query, args=()):
        async with self.state.pool.connection() as conn:
            cur = await conn.execute(query, args)
            return await cur.fetchall() if cur.description else []


@pytest.fixture
async def cfg():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.fail("Set TEST_DATABASE_URL to a test PostgreSQL database")
    name = "test_" + uuid4().hex
    async with await psycopg.AsyncConnection.connect(url, autocommit=True) as conn:
        await conn.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        try:
            yield Settings(
                make_conninfo(url, options="-c search_path=" + name),
                "test-only-secret-at-least-thirty-two-bytes",
                "whsec_aiopen_r2_test",
                True,
                workers=0,
            )
        finally:
            await conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@pytest.fixture
async def api(cfg):
    app = create_app(cfg)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test", trust_env=False
        ) as c,
    ):
        yield Scenario(app, c)


@pytest.fixture
async def live(cfg):
    """SSE uses real TCP and the actual worker loop, including commit-time PG notifications."""
    from dataclasses import replace

    app = create_app(replace(cfg, workers=2))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(
            uvicorn.Config(app, log_level="warning", ws="none", timeout_graceful_shutdown=2)
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if task.done():
                        await task
                        raise RuntimeError("Server failed to start")
                    await asyncio.sleep(0.01)
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=4
            ) as c:
                yield Scenario(app, c)
        finally:
            server.should_exit = True
            await task
