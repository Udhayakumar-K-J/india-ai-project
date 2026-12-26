# Tomato Live

[Live API and Swagger UI](https://tomato-live-api-sg4k.onrender.com/docs) · [Health check](https://tomato-live-api-sg4k.onrender.com/health)

A food delivery backend with JWT roles, a durable dispatch queue, capacity reservations, live customer tracking, signed mock payments and order support. One FastAPI service runs the HTTP API, independent async workers and an SSE gateway. PostgreSQL 16 holds the queue, spatial index, reservations and history. No Redis, broker or model API key is needed.

## Run locally

Install Python 3.12 and Docker with Compose v2. Run these commands from the repository root.

```sh
python scripts/init_env.py
docker compose up -d --build --wait
docker compose build tools
docker compose run --rm tools python -m scripts.demo --url http://api:8000
```

Open [Swagger UI](http://127.0.0.1:8000/docs), [OpenAPI JSON](http://127.0.0.1:8000/openapi.json) or [health](http://127.0.0.1:8000/health). The demo creates a real test order, signs an exact-byte payment, watches the live SSE stream, accepts the offer, moves the rider, queries support and completes delivery. It fails on missing events or an incorrect ETA direction. Test coordinates are synthetic.

The initializer keeps any existing .env. Local Compose exposes only the API on loopback. Stop it with `docker compose down`. The named PostgreSQL volume survives restarts.

### Tests and load simulation

```sh
docker compose run --rm tools
docker compose run --rm tools python -m scripts.simulate --url http://api:8000
docker compose run --rm tools python -m scripts.simulate --url http://api:8000 --orders 300 --riders 100 --race --timeout 120
```

Use an isolated database per simulator run or wait at least 60 seconds for previous riders to go offline. The default run creates 200 orders and 100 moving riders. The race mode sends two accepts concurrently for every offer and requires exactly one HTTP 200 and one 409. Trips are accelerated to five seconds. Each rider pings every five seconds. The simulator reports elapsed time and the 95th percentile from the start of the READY request to acceptance, including time queued when all slots are full.

See [verification and walkthrough](docs/verification.md) for local results, timeout behavior, checks and tradeoffs.

### Python without Docker

Use an empty PostgreSQL 16 database. On Linux, macOS or Git Bash, replace the connection string below with your own. For Windows PowerShell, set each variable with `$env:NAME = "value"` and use the Python launcher in `.venv/Scripts`.

```sh
python -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements-dev.txt
python scripts/init_env.py
set -a
. ./.env
set +a
export DATABASE_URL='postgresql://user:password@localhost:5432/tomato'
export TEST_DATABASE_URL="$DATABASE_URL"
python -m pytest -q
python -m uvicorn tomato.main:app --host 127.0.0.1 --port 8000
```

The app creates tables on startup using an advisory transaction lock. The tests create and remove their own randomly named schemas. Use a dedicated test database with CREATE privileges. On a second terminal in the same virtual environment, run `python -m scripts.demo` or `python -m scripts.simulate --orders 300 --race`.

## API contract

IDs are UUIDs. Authenticated routes require `Authorization: Bearer <token>`. In Swagger's Authorize dialog, paste the raw token. Money uses positive integer minor units throughout. Times are UTC timestamps. All errors use the same structure.

```json
{"error":{"code":"payment_required","message":"Awaiting a successful payment"}}
```

### 1. Create evaluation identities

Send this example to `POST /api/eval/actors`. It is available only with `ENABLE_EVAL=true`. Each rider starts online at the supplied point. The restaurant uses that same location. Later GPS pings replace the seeded fix.

```json
{"riders":2,"restaurants":1,"customers":1,"near":{"lat":13.0827,"lng":80.2707},"rider_capacity":2}
```

The response contains arrays named riders, restaurants and customers. Every entry has id and token. Rider entries also have capacity. Tokens expire in 24 hours. No endpoint lets a caller request an admin token. On a trusted host run `docker compose exec api python -m tomato.admin` or `python -m tomato.admin` with the server environment. Keep the printed token private. An admin can provision the same actor types through `POST /api/admin/actors` when public evaluation hooks are disabled.

### 2. Place and pay

Send `POST /api/orders` as a customer, with a distinct `Idempotency-Key` header for each purchase. Replace the restaurant UUID with one from step 1.

```json
{
  "restaurant_id":"2dcdaff0-3858-42ff-85bf-b838c0bd4292",
  "dropoff":{"lat":13.0927,"lng":80.275},
  "items":[{"name":"Tomato rice","quantity":2,"unit_price":6500}]
}
```

The response includes id, status, total, paid, customer_id, restaurant_id, pickup, dropoff, items, rider_id, rider_location, eta_seconds, created_at and updated_at. This example totals 13000. A simple order may supply `total` instead of priced items. A supplied total must match any priced line items. Prices are mock inputs. A real deployment needs server-owned catalog prices. A duplicate key and equivalent validated payload returns the existing order (200). A conflicting payload returns 409. First creation returns 201.

Send `POST /api/payments/webhook` with the exact JSON wire bytes and `X-Signature: t=<seconds>,v1=<hex>`. Sign ASCII timestamp, a single dot and the unchanged bytes using HMAC-SHA256. See [the signing helper](scripts/simulate.py). Use the evaluator's specified mock secret in the evaluation environment only.

```json
{"id":"evt-100","type":"payment.succeeded","data":{"order_id":"555e16de-8799-4df7-a046-663747d26256","amount":13000}}
```

Payment confirms the exact order total and sets paid to true. The restaurant must still accept. A forged or stale signature returns 401. The tolerance is 300 seconds in either direction. An already processed event, a second payment for the order, an incorrect amount or a cancelled order returns 409. The database records a successful event once.

### 3. Dispatch and delivery

Use `POST /api/orders/{id}/status` with a JSON body such as `{"status":"ACCEPTED"}`.

| Current state | Next state | Who may request it |
| --- | --- | --- |
| PLACED | ACCEPTED | Owning restaurant after payment |
| ACCEPTED | READY | Owning restaurant |
| READY | PICKED_UP | Assigned rider after accepting an offer |
| PICKED_UP | DELIVERED | Assigned rider |
| PLACED or ACCEPTED | CANCELLED | Owning customer or restaurant |
| READY | CANCELLED | Owning restaurant |

Admins can perform these legal transitions. Terminal states are final. Cancellation releases active offers and capacity. A paid cancellation retains payment evidence. Refund processing is outside this mock provider contract.

| Route | Caller and behavior |
| --- | --- |
| POST /api/riders/{id}/location | Matching rider sends `{"lat":13.08,"lng":80.27}` every 5 s |
| GET /api/riders/{id}/offers | Matching rider gets `{"offers":[{"offer_id":"…","order_id":"…","expires_at":"…","distance_m":312}]}` |
| POST /api/riders/{id}/offers/{offerId}/accept | Matching rider, empty body. Returns the assigned order, still READY |
| GET /api/riders/{id}/route | Matching rider gets ordered pickup and dropoff stops with ETAs |
| GET /api/orders/{id} | Customer, restaurant, assigned rider or admin |
| GET /api/orders/{id}/track | Owning customer or admin, SSE |
| POST /api/support/ask | Owning customer or admin |
| GET /api/admin/delays?limit=100&offset=0 | Admin, oldest active stages first |

### 4. Track and ask

```sh
curl -N -H "Authorization: Bearer $CUSTOMER_TOKEN" "$BASE_URL/api/orders/$ORDER_ID/track"
```

Each SSE data field is a full order snapshot. Reconnect with the same bearer token for the latest state. A browser can use streaming fetch with an Authorization header. Token expiry, delivery or cancellation closes the stream. Heartbeats and a database refresh run every 10 seconds. Offline riders are flagged and have no current ETA. Terminal orders stop exposing location. Delivery returns a zero ETA.

```json
{"order_id":"555e16de-8799-4df7-a046-663747d26256","question":"Why is it late?"}
```

An English naive Bayes classifier recognizes tracking and delay questions offline. The read-only tools get_order, get_tracking and classify_delay use a single authorized database snapshot. The response includes answer, order_id, status, eta_seconds, delay_reason and tool_calls. A customer may omit order_id when exactly one order is active. The tool reports an observed stage or stale GPS and leaves unobserved causes unknown. Support does not call a hosted LLM.

## Deploy on Render with Neon

The evaluation deployment runs the API, queue workers and SSE gateway in one free Docker web service on Render. PostgreSQL 16 runs separately on Neon's Free plan. Both services use Singapore.

1. For a new deployment, create a free PostgreSQL 16 project in [Neon](https://console.neon.tech/). In **Connect**, turn off connection pooling and copy the direct TLS connection string. The API uses its own pool and holds a dedicated connection for PostgreSQL LISTEN. A [transaction pooler](https://neon.com/docs/connect/connection-pooling) would break that listener.
2. [Open the Blueprint](https://dashboard.render.com/blueprint/new?repo=https://github.com/Udhayakumar-K-J/india-ai-project) and review the single free web service. Supply the direct connection string as `DATABASE_URL` and the evaluator's mock signing key as `WEBHOOK_SECRET`. The Blueprint generates `JWT_SECRET`. Keep these values out of Git. For an existing service, edit its **Environment** page and select **Save and deploy**. The Blueprint leaves these externally supplied values alone on subsequent syncs.
3. The image binds to `PORT` and creates the tables at startup. Check `/health` and `/docs`, then run `python -m scripts.demo --url https://YOUR-SERVICE.onrender.com` to verify the order flow. Recreate evaluation actors after switching to an empty database.

[Render Free](https://render.com/docs/free) sleeps after 15 minutes without inbound traffic. The first request can take about a minute. [Neon Free](https://neon.com/docs/introduction/plans) has monthly compute and transfer limits. Avoid continuous keep-alive pings because the workers poll while the service is awake. This setup is for evaluation and has no uptime guarantee.

Service automatic deploys are turned off. Deploy the latest commit manually after code changes. For non-evaluation use, disable ENABLE_EVAL, set a fresh private webhook key and rotate JWT_SECRET to invalidate evaluation tokens. Do not use real customer information with the evaluation hooks enabled.

| Variable | Meaning |
| --- | --- |
| DATABASE_URL | PostgreSQL URL with direct session support for LISTEN |
| JWT_SECRET | At least 32 random bytes, generated by Render or the local setup script |
| WEBHOOK_SECRET | Shared signing key, supplied externally on Render |
| ENABLE_EVAL | Defaults to false in code. Enabled for the demo environments |
| DISPATCH_WORKERS | Defaults to 3. Set to 0 on an API replica only if another replica processes jobs |
| RADIUS_M / SURGE_RADIUS_M | 5000 / 8000 by default. Both may be set equal to enforce a fixed radius |
| TEST_DATABASE_URL | PostgreSQL URL for integration tests only |

## Code map

| File | Responsibility |
| --- | --- |
| [schema.sql](tomato/schema.sql) | Spatial, queue, audit and uniqueness constraints |
| [orders.py](tomato/orders.py), [payments.py](tomato/payments.py) | Order state, idempotency, signed payment events |
| [dispatch.py](tomato/dispatch.py), [riders.py](tomato/riders.py) | Async workers, GPS writes, offers, acceptance |
| [routing.py](tomato/routing.py), [tracking.py](tomato/tracking.py) | Pair routing, ETA, PostgreSQL notifications and SSE |
| [support.py](tomato/support.py) | Intent model, grounded support and ops |
| [tests](tests) | PostgreSQL integration and actual TCP streaming tests |
