import asyncio
import json

import pytest

from scripts.simulate import auth
from tomato.dispatch import bounds
from tomato.routing import distance


async def test_concurrent_dispatch_accept_delivery_release(api):
    await api.actors(1, capacity=2)
    order_ids = set(await asyncio.gather(*(api.ready() for _ in range(12))))
    # The HTTP handler never dispatches, even with twelve READY orders.
    assert await api.offers() == []
    await asyncio.gather(*(api.dispatch() for _ in range(24)))
    offers = await api.offers()
    assert len(offers) == 2
    assert len({o["order_id"] for o in offers}) == 2
    for offer in offers:
        replies = await asyncio.gather(*(api.take(offer) for _ in range(15)))
        assert sorted(r.status_code for r in replies) == [200] + [409] * 14
        assert offer["order_id"] in order_ids
    await api.sql("UPDATE jobs SET run_at=now()")
    await asyncio.gather(*(api.dispatch() for _ in range(12)))
    assert await api.offers() == []
    assert len(await api.sql("SELECT * FROM offers WHERE state='ASSIGNED'")) == 2
    oid = offers[0]["order_id"]
    assert (await api.status(oid, "DELIVERED", api.r)).status_code == 409
    assert (await api.status(oid, "PICKED_UP", api.r)).status_code == 200
    assert (await api.status(oid, "CANCELLED", api.admin)).status_code == 409
    assert (await api.status(oid, "DELIVERED", api.r)).status_code == 200
    await api.sql("UPDATE jobs SET run_at=now()")
    await asyncio.gather(*(api.dispatch() for _ in range(12)))
    available = await api.offers()
    assert len(available) == 1 and available[0]["order_id"] != oid
    assert len(await api.sql("SELECT * FROM offers WHERE state IN ('OPEN','ASSIGNED')")) == 2
    delivered = (await api.get(oid)).json()
    assert delivered["rider_location"] is None and delivered["eta_seconds"] == 0


async def test_nearest_timeout_and_old_offer_cannot_win(api):
    await api.actors(3, 1)
    near, next_rider, far = api.riders
    for rider, lat in [(near, 13.051), (next_rider, 13.055), (far, 13.07)]:
        (await api.ping(rider, lat, 80.21)).raise_for_status()
    oid = await api.ready()
    await asyncio.gather(*(api.dispatch() for _ in range(10)))
    offered = (await api.offers(near))[0]
    assert offered["order_id"] == oid and 110 <= offered["distance_m"] <= 112
    assert not await api.offers(next_rider)
    assert (await api.take(offered, far)).status_code == 404
    window = await api.sql("SELECT extract(epoch from expires_at-issued_at) AS seconds FROM offers")
    assert 29.9 <= float(window[0]["seconds"]) <= 30.1
    # Move the stored deadline into the past without a 30-second wall-clock sleep.
    await api.sql("UPDATE offers SET expires_at=now()-interval '1 second'")
    assert (await api.take(offered, near)).status_code == 409
    assert not await api.offers(near)
    await api.sql("UPDATE jobs SET run_at=now()")
    await asyncio.gather(*(api.dispatch() for _ in range(8)))
    second = (await api.offers(next_rider))[0]
    assert offered["offer_id"] != second["offer_id"]
    late, winner = await asyncio.gather(api.take(offered, near), api.take(second, next_rider))
    assert (late.status_code, winner.status_code) == (409, 200)
    assert (await api.get(oid)).json()["rider_id"] == next_rider["id"]
    assert (await api.status(oid, "PICKED_UP", near)).status_code == 403
    assert not await api.sql("SELECT * FROM jobs")


async def test_silent_or_outside_then_reconnect(api):
    await api.actors(2)
    await api.ping(api.riders[1], 13.21, 80.21)
    await api.sql(
        "UPDATE locations SET seen_at=now()-interval '60 seconds' WHERE rider_id=%s", (api.r["id"],)
    )
    await api.ready()
    await api.dispatch()
    assert not await api.sql("SELECT * FROM offers")
    await api.ping(api.r, 13.05, 80.21)
    await api.sql("UPDATE jobs SET run_at=now()")
    await api.dispatch()
    f = (await api.offers())[0]
    await api.sql("UPDATE locations SET seen_at=now()-interval '61 seconds'")
    assert (await api.take(f)).status_code == 409
    await api.ping(api.r, 13.05, 80.21)
    assert (await api.take(f)).status_code == 200


async def test_cancel_accept_race_clears_every_slot(api):
    await api.actors()
    oid = await api.ready()
    await api.dispatch()
    f = (await api.offers())[0]
    cancel, accept = await asyncio.gather(api.status(oid, "CANCELLED"), api.take(f))
    assert cancel.status_code == 200 and accept.status_code in (200, 409)
    assert (await api.get(oid)).json()["status"] == "CANCELLED"
    assert not await api.sql("SELECT * FROM offers WHERE state IN ('OPEN','ASSIGNED')")
    assert not await api.sql("SELECT * FROM jobs")
    assert (await api.take(f)).status_code == 409


async def test_surge_uses_extended_radius(api):
    await api.actors()
    await api.ping(api.r, 13.105, 80.21)
    await api.ready()
    await api.dispatch()
    assert not await api.offers()
    await asyncio.gather(*(api.ready() for _ in range(19)))
    await api.sql("UPDATE jobs SET run_at=now()")
    await api.dispatch()
    assert (await api.offers())[0]["distance_m"] > 5000
    assert (await api.sql("SELECT radius_m FROM offers"))[0]["radius_m"] == 8000


async def test_realtime_over_actual_http(live):
    await live.actors()
    oid = await live.ready()
    path = f"/api/orders/{oid}/track"
    assert (await live.client.get(path, headers=auth(live.c2))).status_code == 403
    async with live.client.stream("GET", path, headers=auth(live.c)) as stream:
        assert stream.headers["content-type"].startswith("text/event-stream")
        lines = stream.aiter_lines()

        async def until(predicate):
            async with asyncio.timeout(3):
                async for line in lines:
                    if line.startswith("data: "):
                        data = json.loads(line[6:])
                        assert data["id"] == oid
                        if predicate(data):
                            return data
            pytest.fail("SSE ended too early")

        first = await until(lambda d: d["status"] == "READY")
        assert first["rider_id"] is None
        async with asyncio.timeout(3):
            while not (offers := await live.offers()):  # noqa: ASYNC110 - poll public API
                await asyncio.sleep(0.03)
        (await live.take(offers[0])).raise_for_status()
        assigned = await until(lambda d: d["rider_id"] == live.r["id"])
        assert assigned["eta_seconds"] > 0
        (await live.status(oid, "PICKED_UP", live.r)).raise_for_status()
        picked = await until(lambda d: d["status"] == "PICKED_UP")
        (await live.ping(live.r, 13.059, 80.229)).raise_for_status()
        moved = await until(lambda d: d["rider_location"]["lat"] == 13.059)
        assert 0 < moved["eta_seconds"] < picked["eta_seconds"]
        (await live.status(oid, "DELIVERED", live.r)).raise_for_status()
        final = await until(lambda d: d["status"] == "DELIVERED")
        assert final["eta_seconds"] == 0 and final["rider_location"] is None


def test_spatial_prefilter_handles_poles_and_dateline():
    assert bounds(89.999, 31, 5000)["west"] == -180
    box = bounds(0, 179.999, 5000)
    assert box["west"] == -180 and box["east"] == 180
    assert 220 < distance({"lat": 0, "lng": 179.999}, {"lat": 0, "lng": -179.999}) < 224


async def test_two_order_route_and_customer_isolation(api):
    await api.actors(1, 2)
    api.drop = {"lat": 13.08, "lng": 80.21}
    far = await api.ready()
    api.drop = {"lat": 13.06, "lng": 80.21}
    close = await api.ready()
    await api.dispatch()
    await api.dispatch()
    for f in await api.offers():
        (await api.take(f)).raise_for_status()
    url = f"/api/riders/{api.r['id']}/route"
    assert (await api.client.get(url, headers=auth(api.c))).status_code == 403
    result = await api.client.get(url, headers=auth(api.r))
    stops = result.raise_for_status().json()["stops"]
    assert [s["action"] for s in stops] == ["pickup", "pickup", "dropoff", "dropoff"]
    assert [s["order_id"] for s in stops[2:]] == [close, far]
    far_view = await api.get(far)
    assert close not in far_view.text
    assert far_view.json()["eta_seconds"] == stops[-1]["eta_seconds"]
    (await api.status(close, "CANCELLED")).raise_for_status()
    assert (await api.get(far)).json()["eta_seconds"] < stops[-1]["eta_seconds"]
