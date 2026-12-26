"""Exercise the evaluation API using only HTTP requests, including a live SSE stream."""

import argparse
import asyncio
import json
import os
import secrets
from uuid import uuid4

import httpx

from scripts.simulate import auth, require, sign


async def main(base):
    # A separate test location keeps unrelated evaluation riders out of this demo.
    lat = round(10 + secrets.randbelow(150000) / 10000, 4)
    lng = round(74 + secrets.randbelow(60000) / 10000, 4)
    pickup = {"lat": lat, "lng": lng}
    dropoff = {"lat": lat + 0.012, "lng": lng}
    async with httpx.AsyncClient(
        base_url=base.rstrip("/") + "/api/", timeout=90, trust_env=False
    ) as c:

        async def post(path, actor=None, headers=None, **kwargs):
            r = await c.post(
                path, headers={**(auth(actor) if actor else {}), **(headers or {})}, **kwargs
            )
            if not r.is_success:
                raise RuntimeError(f"{path} gave HTTP {r.status_code} {r.text[:200]}")
            return r.json()

        actors = await post(
            "eval/actors",
            json={
                "customers": 1,
                "restaurants": 1,
                "riders": 1,
                "near": pickup,
                "rider_capacity": 2,
            },
        )
        customer, shop, rider = [actors[k][0] for k in ("customers", "restaurants", "riders")]
        order = await post(
            "orders",
            customer,
            {"Idempotency-Key": uuid4().hex},
            json={"restaurant_id": shop["id"], "dropoff": dropoff, "total": 12500},
        )
        oid = order["id"]
        path = f"orders/{oid}"
        print("Order", oid)
        async with c.stream("GET", path + "/track", headers=auth(customer)) as stream:
            stream.raise_for_status()
            lines = stream.aiter_lines()

            async def wait_for(predicate):
                async with asyncio.timeout(15):
                    async for line in lines:
                        if line.startswith("data: "):
                            data = json.loads(line[6:])
                            if predicate(data):
                                print(
                                    f"SSE {data['status']:<10} paid={data['paid']} rider={data['rider_id']} ETA seconds={data['eta_seconds']}"
                                )
                                return data
                raise RuntimeError("Missing SSE update")

            await wait_for(lambda d: d["status"] == "PLACED")
            raw = json.dumps(
                {
                    "id": uuid4().hex,
                    "type": "payment.succeeded",
                    "data": {"order_id": oid, "amount": order["total"]},
                }
            ).encode()
            sig = sign(raw, os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test"))
            await post("payments/webhook", headers=sig, content=raw)
            await wait_for(lambda d: d["paid"])
            for step in ("ACCEPTED", "READY"):
                await post(path + "/status", shop, json={"status": step})
                await wait_for(lambda d, step=step: d["status"] == step)
            prefix = f"riders/{rider['id']}"
            async with asyncio.timeout(15):
                while True:
                    reply = await c.get(prefix + "/offers", headers=auth(rider))
                    offers = reply.raise_for_status().json()["offers"]
                    if offers:
                        break
                    await asyncio.sleep(0.25)
            await post(prefix + "/offers/" + offers[0]["offer_id"] + "/accept", rider)
            await wait_for(lambda d: d["rider_id"] == rider["id"])
            await post(path + "/status", rider, json={"status": "PICKED_UP"})
            initial = await wait_for(lambda d: d["status"] == "PICKED_UP")
            await post(prefix + "/location", rider, json={"lat": lat + 0.009, "lng": lng})
            await wait_for(lambda d: d["eta_seconds"] < initial["eta_seconds"])
            for question in ("Where is my order?", "Why is it late?"):
                answer = await post(
                    "support/ask", customer, json={"order_id": oid, "question": question}
                )
                require(answer["status"] == "PICKED_UP", "Incorrect support status")
                print(question, answer["answer"])
            await post(path + "/status", rider, json={"status": "DELIVERED"})
            await wait_for(lambda d: d["status"] == "DELIVERED")
        print("Walkthrough passed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    asyncio.run(main(parser.parse_args().url))
