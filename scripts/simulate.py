"""HTTP-only simulator. Use against a fresh, isolated evaluation database."""

import argparse
import asyncio
import hashlib
import hmac
import json
import math
import os
import random
import time
from uuid import uuid4

import httpx


def auth(actor):
    return {"Authorization": "Bearer " + actor["token"]}


def sign(body, secret):
    t = str(int(time.time()))
    signature = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    return {"X-Signature": f"t={t},v1={signature}", "Content-Type": "application/json"}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


class Simulator:
    def __init__(self, client, args):
        self.c = client
        self.args = args
        self.requests = asyncio.Semaphore(args.concurrency)
        self.near = {"lat": 13.0827, "lng": 80.2707}
        self.ready = {}
        self.accepted = {}
        self.delivered = set()
        self.latencies = []
        self.pings = 0
        self.largest_load = 0
        self.replays_rejected = 0
        self.begin = asyncio.Event()
        self.rng = random.Random(19)

    async def call(self, method, path, actor=None, headers=None, **kwargs):
        async with self.requests:
            r = await self.c.request(
                method,
                path,
                headers={**(auth(actor) if actor else {}), **(headers or {})},
                **kwargs,
            )
        if not r.is_success:
            raise RuntimeError(f"{method} {path} returned {r.status_code} {r.text[:240]}")
        return r.json()

    async def status(self, oid, value, actor):
        result = await self.call("POST", f"orders/{oid}/status", actor, json={"status": value})
        require(result["status"] == value, "Unexpected order state")
        return result

    async def place(self, n):
        restaurant = self.restaurants[n % len(self.restaurants)]
        customer = self.customers[n % len(self.customers)]
        pos = {
            "lat": self.near["lat"] + self.rng.uniform(-0.01, 0.01),
            "lng": self.near["lng"] + self.rng.uniform(-0.01, 0.01),
        }
        order = await self.call(
            "POST",
            "orders",
            customer,
            headers={"Idempotency-Key": uuid4().hex},
            json={
                "restaurant_id": restaurant["id"],
                "dropoff": pos,
                "items": [{"name": "Meal", "quantity": 1, "unit_price": 12500 + n}],
            },
        )
        oid = order["id"]
        body = json.dumps(
            {
                "id": uuid4().hex,
                "type": "payment.succeeded",
                "data": {"order_id": oid, "amount": order["total"]},
            }
        ).encode()
        await self.call(
            "POST", "payments/webhook", headers=sign(body, self.args.secret), content=body
        )
        await self.status(oid, "ACCEPTED", restaurant)
        self.ready[oid] = time.monotonic()
        await self.status(oid, "READY", restaurant)
        self.begin.set()

    async def move(self, rider, i):
        step = 0
        while len(self.delivered) < self.args.orders:
            angle = (i * 2 * math.pi / self.args.riders) + step * 0.04
            radius = 0.003 + 0.007 * (i % 11) / 11
            pos = {
                "lat": self.near["lat"] + radius * math.cos(angle),
                "lng": self.near["lng"] + radius * math.sin(angle),
            }
            await self.call("POST", f"riders/{rider['id']}/location", rider, json=pos)
            self.pings += 1
            step += 1
            try:
                await asyncio.wait_for(self.finished.wait(), 5)
                return
            except TimeoutError:
                pass

    async def take(self, rider, offer):
        path = f"riders/{rider['id']}/offers/{offer['offer_id']}/accept"
        if self.args.race:

            async def send():
                async with self.requests:
                    return await self.c.post(path, headers=auth(rider))

            results = await asyncio.gather(send(), send())
            codes = sorted(r.status_code for r in results)
            require(
                codes == [200, 409], f"Expected one winner and one replay rejection, got {codes}"
            )
            self.replays_rejected += 1
            order = next(r.json() for r in results if r.status_code == 200)
        else:
            order = await self.call("POST", path, rider)
        oid = offer["order_id"]
        require(oid in self.ready and oid == order["id"], "Unexpected order. Use a clean database.")
        require(oid not in self.accepted, "Double assignment")
        require(order["rider_id"] == rider["id"], "Wrong rider")
        self.accepted[oid] = rider["id"]
        self.latencies.append(time.monotonic() - self.ready[oid])
        return oid

    async def deliver(self, rider, oid):
        await self.status(oid, "PICKED_UP", rider)
        await asyncio.sleep(self.args.trip_seconds)
        order = await self.status(oid, "DELIVERED", rider)
        require(order["rider_id"] == self.accepted[oid], "Rider changed")
        self.delivered.add(oid)
        if len(self.delivered) == self.args.orders:
            self.finished.set()

    async def drive(self, rider):
        await self.begin.wait()
        active = {}
        async with asyncio.TaskGroup() as trips:
            while len(self.delivered) < self.args.orders:
                result = await self.call("GET", f"riders/{rider['id']}/offers", rider)
                active = {oid: task for oid, task in active.items() if oid not in self.delivered}
                offers = result["offers"]
                require(len(active) + len(offers) <= rider["capacity"], "Rider capacity exceeded")
                for f in offers:
                    oid = await self.take(rider, f)
                    active[oid] = trips.create_task(self.deliver(rider, oid))
                self.largest_load = max(self.largest_load, len(active))
                await asyncio.sleep(0.35 + self.rng.random() * 0.15)

    async def run(self):
        start = time.monotonic()
        self.finished = asyncio.Event()
        data = await self.call(
            "POST",
            "eval/actors",
            json={
                "riders": self.args.riders,
                "restaurants": 10,
                "customers": min(100, self.args.orders),
                "near": self.near,
                "rider_capacity": 2,
            },
        )
        self.restaurants = data["restaurants"]
        self.customers = data["customers"]
        async with asyncio.TaskGroup() as tasks:
            for i, rider in enumerate(data["riders"]):
                tasks.create_task(self.move(rider, i))
                tasks.create_task(self.drive(rider))
            for i in range(self.args.orders):
                tasks.create_task(self.place(i))
        require(len(self.accepted) == len(self.delivered) == self.args.orders, "Missing deliveries")
        return {
            "orders": self.args.orders,
            "riders": self.args.riders,
            "delivered": len(self.delivered),
            "unique_assignments": len(self.accepted),
            "rejected_duplicate_accepts": self.replays_rejected,
            "max_observed_load": self.largest_load,
            "location_pings": self.pings,
            "seconds": round(time.monotonic() - start, 3),
            "ready_request_to_accept_p95_s": round(
                sorted(self.latencies)[math.ceil(0.95 * len(self.latencies)) - 1], 3
            ),
        }


async def main(args):
    async with httpx.AsyncClient(
        base_url=args.url.rstrip("/") + "/api/",
        timeout=20,
        trust_env=False,
        limits=httpx.Limits(
            max_connections=args.concurrency, max_keepalive_connections=args.concurrency
        ),
    ) as client:
        sim = Simulator(client, args)
        try:
            result = await asyncio.wait_for(sim.run(), args.timeout)
            print(json.dumps(result, indent=2))
        except TimeoutError:
            raise SystemExit(
                f"Deadline exceeded. Delivered {len(sim.delivered)} / {args.orders}"
            ) from None


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--url", default="http://127.0.0.1:8000")
    p.add_argument("--orders", type=int, default=200)
    p.add_argument("--riders", type=int, default=100)
    p.add_argument("--concurrency", type=int, default=32)
    p.add_argument("--timeout", type=float, default=120)
    p.add_argument("--trip-seconds", type=float, default=5)
    p.add_argument("--race", action="store_true", help="Send two parallel accepts per offer")
    p.set_defaults(secret=os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test"))
    args = p.parse_args()
    if (
        min(args.orders, args.riders, args.concurrency, args.timeout) <= 0
        or args.riders > 1000
        or args.trip_seconds < 0
    ):
        p.error("Supply positive counts, at most 1000 riders and a nonnegative trip duration")
    asyncio.run(main(args))
