# Verification and walkthrough

## Local measurements

The setup used Python 3.12, Uvicorn, three dispatch workers, a real PostgreSQL 16.2 server and a separate HTTP client on the same host. Both runs used synthetic riders at capacity two and accelerated trips lasting five seconds. These measurements describe local runs only. Internet latency, instance size, database contention and real delivery time will change them.

| Metric | Default run | Concurrent duplicate accepts |
| --- | ---: | ---: |
| Moving riders | 100 | 100 |
| Created and delivered | 200 | 300 |
| Unique accepted orders | 200 | 300 |
| Duplicate accepts rejected | No duplicates sent | 300 |
| Highest observed load | 2 | 2 |
| Location writes | 300 | 500 |
| Elapsed | 12.345 s | 25.975 s |
| READY request to acceptance, p95 | 2.827 s | 14.119 s |

The second run bursts 300 orders into 200 available slots. The extra orders wait for capacity to be released. A database check after the race found 300 completed offers for 300 different orders, a maximum historical load of two, and no remaining queue rows. The simulator aborts on a missed deadline, unexpected rider, excess load, duplicate assignment or unexpected response code. Reproduce the local tests and simulation with the commands in the README.

## How do workers prevent double assignment?

1. READY and the jobs row commit together. The request ends after enqueueing. A worker can be restarted without reconstructing an in-memory queue.
2. A worker selects a due job and locks the order using FOR UPDATE SKIP LOCKED. Other workers can process different orders. After obtaining the lock the worker rechecks the job and state.
3. Capacity is represented by physical slot rows. The worker locks the nearest eligible slot. An OPEN offer already occupies the slot. Accepting it changes the state to ASSIGNED without taking an additional slot.
4. Partial unique indexes enforce one active offer per order and per slot. A separate unique index covers every previously accepted offer for an order. A conflict reschedules work. A crash before commit rolls the transaction back.
5. Delivery and permitted cancellation release capacity in the same transaction as the order transition. Customer and restaurant access use the owner IDs stored on the order. Pickup and delivery check the accepted rider.

## What if the rider accepts late?

The deadline lives in PostgreSQL. Acceptance locks the order, then conditionally updates only an OPEN offer whose deadline is still in the future and whose rider has pinged in the last 60 seconds. At the deadline or later, acceptance returns 409, even if the expiry worker has stopped. Once the job is due again a worker expires the offer, releases the slot and selects the closest untried rider. If all have timed out, retries start with the least recently offered rider. Each attempt has a new UUID. No transaction sleeps through the 30-second window.

## How do location writes scale?

With N riders, steady five-second pings produce roughly N/5 updates per second. GPS fixes overwrite a single row per rider. A GiST point index narrows candidates to a bounding box, then a Haversine filter enforces the circular radius. Longitude wrapping and polar caps use a full longitude range to avoid missing nearby riders. A database clock cutoff excludes silent riders on every search. A fresh ping immediately restores eligibility.

Only active assigned orders receive a PostgreSQL NOTIFY carrying an order ID. Each API instance uses one LISTEN connection and coalesces slow subscribers to their latest snapshot. A location ping never appends a GPS history row. Disconnected clients receive the current snapshot on reconnect. An idle stream periodically rechecks location freshness and recovers from missed notifications. SSE is a current-state feed, not a durable event log.

## Route, delay and surge rules

- For two active orders, evaluate feasible pickup and delivery sequences, preserve pickup precedence and minimize total straight-line distance. Larger capacities use a nearest-legal-stop heuristic. The proposed itinerary never exposes another order to a customer. Actual transitions still depend on rider updates.
- The ETA uses remaining stops, 20 km/h, a 1.25 road-distance multiplier and 60 seconds per pending pickup. Fresh pings or changes to a shared route recalculate it. It is an estimate without traffic or street routing.
- At 20 or more due jobs the search expands from 5 km to 8 km. The nearest eligible slot still wins. A failed search retries with capped backoff up to two seconds.
- Token buckets limit location and support traffic per actor, plus evaluation provisioning per source IP. Buckets are local to each process. For a global limit across replicas use a shared gateway.
- Ops thresholds are 5 minutes from payment to restaurant acceptance, 20 minutes for prep, 30 seconds for assignment, 10 minutes to pickup and 30 minutes in transit. The classifier reports stages and GPS freshness. It has no evidence about traffic, weather or kitchen staffing.

## Read-only SQL checks

Run against a database used solely for the simulation. The first two checks should return no rows. The last one reports peak historical load for completed trips.

```sql
SELECT order_id, count(*) FROM offers WHERE accepted_at IS NOT NULL
GROUP BY order_id HAVING count(*) > 1;

SELECT rider_id, slot, count(*) FROM offers WHERE state IN ('OPEN','ASSIGNED')
GROUP BY rider_id, slot HAVING count(*) > 1;

WITH events AS (
  SELECT rider_id, accepted_at AS t, 1 AS delta FROM offers WHERE state='COMPLETED'
  UNION ALL
  SELECT f.rider_id, o.changed_at, -1 FROM offers f
  JOIN orders o ON o.id=f.order_id WHERE f.state='COMPLETED'
), loads AS (
  SELECT rider_id, sum(delta) OVER (PARTITION BY rider_id ORDER BY t,delta) AS n FROM events
)
SELECT max(n) FROM loads;
```
