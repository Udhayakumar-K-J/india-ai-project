import asyncio
import hashlib
import hmac
import time
from dataclasses import replace
from uuid import uuid4

import httpx
import jwt

from scripts.simulate import auth, sign
from tomato.main import create_app


async def test_base_url_opens_swagger_and_unknown_paths_still_return_404(api):
    result = await api.client.get("/", follow_redirects=True)
    assert result.status_code == 200
    assert result.url.path == "/docs" and "SwaggerUI" in result.text
    assert (await api.client.head("/")).headers["location"] == "/docs"
    missing = await api.client.get("/api/missing")
    assert missing.status_code == 404
    assert missing.json()["error"]["code"] == "http_error"


async def test_schema_auth_and_validation(api):
    await api.actors()
    docs = await api.client.get("/docs")
    assert docs.status_code == 200 and "SwaggerUI" in docs.text
    schema = (await api.client.get("/openapi.json")).json()
    assert "Webhook" in schema["components"]["schemas"]
    assert (
        "text/event-stream"
        in schema["paths"]["/api/orders/{id}/track"]["get"]["responses"]["200"]["content"]
    )
    assert (await api.client.get("/health")).json()["status"] == "ok"
    no_key = await api.client.post("/api/orders", json=api.payload(), headers=auth(api.c))
    assert no_key.status_code == 422 and no_key.json()["error"]["code"] == "validation_error"
    for token in [
        "garbage",
        jwt.encode(
            {"sub": str(uuid4()), "role": "admin", "exp": 1},
            api.state.cfg.jwt_secret,
            algorithm="HS256",
        ),
    ]:
        reply = await api.client.get(
            "/api/admin/delays", headers={"Authorization": "Bearer " + token}
        )
        assert reply.status_code == 401 and set(reply.json()) == {"error"}
    assert (await api.create(who=api.t)).status_code == 403
    assert (await api.create(body={**api.payload(), "total": 50})).status_code == 422
    assert (
        await api.create(body={**api.payload(), "customer_id": api.c2["id"]})
    ).status_code == 403
    assert (await api.ping(api.r, 90.1, 20)).status_code == 422
    assert (
        await api.client.post(
            "/api/riders/" + api.r["id"] + "/location", headers=auth(api.c), json=api.point
        )
    ).status_code == 403


async def test_eval_flag_disabled(cfg):
    app = create_app(replace(cfg, enable_eval=False, webhook_secret="private-example"))
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c,
    ):
        r = await c.post("/api/eval/actors", json={"near": {"lat": 0, "lng": 0}})
        assert r.status_code == 404


async def test_idempotency_parallel_scoped(api):
    await api.actors()
    replies = await asyncio.gather(*(api.create("purchase-1") for _ in range(25)))
    assert [r.status_code for r in replies].count(201) == 1
    assert {r.status_code for r in replies} == {200, 201}
    assert len({r.json()["id"] for r in replies}) == 1
    assert (
        await api.create("purchase-1", body={**api.payload(), "dropoff": api.point})
    ).status_code == 409
    assert (await api.create("purchase-1", who=api.c2)).status_code == 201
    assert len(await api.sql("SELECT id FROM orders")) == 2


async def test_payment_tamper_timestamp_replay_amount(api):
    await api.actors()
    oid = (await api.create()).json()["id"]
    assert (await api.status(oid, "ACCEPTED")).status_code == 409
    body = api.payment(oid, event="one")
    key = api.state.cfg.webhook_secret
    assert (await api.pay(body + b" ", sign(body, key))).status_code == 401
    for delta in (-305, 305):
        t = str(int(time.time()) + delta)
        v = hmac.new(key.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
        assert (await api.pay(body, {"X-Signature": f"t={t},v1={v}"})).status_code == 401
    assert (await api.pay(api.payment(oid, amount=1))).status_code == 409
    assert (await api.pay(b"wrong-json")).status_code == 422
    assert (await api.get(oid)).json()["paid"] is False
    replies = await asyncio.gather(*(api.pay(body) for _ in range(15)))
    assert sorted(r.status_code for r in replies) == [200] + [409] * 14
    assert (await api.pay(api.payment(oid))).status_code == 409
    other = (await api.create()).json()["id"]
    assert (await api.pay(api.payment(other, event="one"))).status_code == 409
    assert (await api.get(other)).json()["paid"] is False
    assert len(await api.sql("SELECT * FROM payments")) == 1


async def test_roles_and_transitions(api):
    await api.actors(2)
    oid = (await api.create()).json()["id"]
    assert (await api.get(oid, api.c2)).status_code == 403
    assert (await api.status(oid, "READY")).status_code == 409
    assert (await api.status(oid, "ACCEPTED", api.t2)).status_code == 403
    assert (await api.status(oid, "ACCEPTED", api.c)).status_code == 403
    assert (await api.status(oid, "CANCELLED", api.c)).status_code == 200
    assert (await api.pay(api.payment(oid))).status_code == 409
    assert (await api.status(oid, "ACCEPTED")).status_code == 409
    oid = await api.ready()
    assert (await api.status(oid, "PICKED_UP", api.admin)).status_code == 409
    assert (await api.status(oid, "CANCELLED", api.c)).status_code == 409
    assert (await api.status(oid, "CANCELLED", api.t)).status_code == 200
    assert not await api.dispatch()
    assert not await api.sql("SELECT * FROM jobs")


async def test_support_and_ops(api):
    await api.actors()
    oid = await api.ready()
    await api.sql("UPDATE orders SET changed_at=now()-interval '90 seconds' WHERE id=%s", (oid,))

    async def ask(q, user=None, order_id=oid):
        return await api.client.post(
            "/api/support/ask",
            json={"order_id": order_id, "question": q},
            headers=auth(user or api.c),
        )

    r = (await ask("why is it late?")).json()
    assert r["status"] == "READY" and r["delay_reason"] == "RIDER_SEARCH"
    assert "unknown" in r["answer"] and "traffic" not in r["answer"]
    assert r["tool_calls"] == ["get_order", "get_tracking", "classify_delay"]
    assert (await ask("where is my order?", api.c2)).status_code == 403
    assert (await ask("where is my order?", order_id=str(uuid4()))).status_code == 404
    assert (await ask("where is my order?", order_id=None)).json()["order_id"] == oid
    assert (await ask("write a sonnet")).status_code == 422
    assert (await api.client.get("/api/admin/delays", headers=auth(api.c))).status_code == 403
    ops = await api.client.get("/api/admin/delays", headers=auth(api.admin))
    assert ops.json()[0]["delay_reason"] == "RIDER_SEARCH"
    await api.dispatch()
    await api.take((await api.offers())[0])
    tracked = (await ask("where is my order?")).json()
    assert tracked["eta_seconds"] > 0 and "13.05000" in tracked["answer"]
    await api.sql("UPDATE locations SET seen_at=now()-interval '61 seconds'")
    stale = (await ask("why is it late?")).json()
    assert stale["delay_reason"] == "STALE_GPS" and stale["eta_seconds"] is None
    assert "13.05000" not in stale["answer"]


async def test_rate_limit_is_per_actor(api):
    await api.actors(2)
    results = await asyncio.gather(*(api.ping(api.r, 13, 80) for _ in range(45)))
    assert 429 in [r.status_code for r in results]
    assert (await api.ping(api.riders[1], 13, 80)).status_code == 200
