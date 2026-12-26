-- Bootstrap is atomic, even with several application replicas starting together.
SELECT pg_advisory_xact_lock(5481801);

CREATE TABLE IF NOT EXISTS actors (
    id uuid PRIMARY KEY,
    role text NOT NULL CHECK (role IN ('rider','restaurant','customer','admin')),
    lat double precision CHECK (lat BETWEEN -90 AND 90),
    lng double precision CHECK (lng BETWEEN -180 AND 180),
    CHECK ((role='restaurant') = (lat IS NOT NULL AND lng IS NOT NULL))
);
-- A rider's capacity is the number of physical slots issued at provisioning.
CREATE TABLE IF NOT EXISTS slots (
    rider_id uuid REFERENCES actors(id),
    slot smallint CHECK (slot BETWEEN 1 AND 10),
    PRIMARY KEY (rider_id, slot)
);
CREATE TABLE IF NOT EXISTS locations (
    rider_id uuid PRIMARY KEY REFERENCES actors(id),
    lat double precision NOT NULL CHECK (lat BETWEEN -90 AND 90),
    lng double precision NOT NULL CHECK (lng BETWEEN -180 AND 180),
    seen_at timestamptz NOT NULL DEFAULT clock_timestamp()
) WITH (fillfactor=75);
CREATE INDEX IF NOT EXISTS location_point ON locations USING gist (point(lng, lat));

CREATE TABLE IF NOT EXISTS orders (
    id uuid PRIMARY KEY,
    customer_id uuid NOT NULL REFERENCES actors(id),
    restaurant_id uuid NOT NULL REFERENCES actors(id),
    idem_key text NOT NULL,
    request_hash text NOT NULL,
    total bigint NOT NULL CHECK (total > 0),
    items jsonb NOT NULL,
    drop_lat double precision NOT NULL CHECK (drop_lat BETWEEN -90 AND 90),
    drop_lng double precision NOT NULL CHECK (drop_lng BETWEEN -180 AND 180),
    status text NOT NULL DEFAULT 'PLACED' CHECK
        (status IN ('PLACED','ACCEPTED','READY','PICKED_UP','DELIVERED','CANCELLED')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    paid_at timestamptz,
    CHECK (paid_at IS NOT NULL OR status IN ('PLACED','CANCELLED')),
    UNIQUE (customer_id, idem_key)
);
CREATE INDEX IF NOT EXISTS active_orders ON orders(changed_at)
    WHERE status NOT IN ('DELIVERED','CANCELLED');

CREATE TABLE IF NOT EXISTS order_history (
    seq bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id),
    kind text NOT NULL,
    actor_id uuid REFERENCES actors(id),
    at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX IF NOT EXISTS audit_order ON order_history(order_id,seq);

CREATE TABLE IF NOT EXISTS payments (
    event_id text PRIMARY KEY,
    order_id uuid UNIQUE NOT NULL REFERENCES orders(id),
    amount bigint NOT NULL CHECK (amount > 0),
    received_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Exactly one outstanding job per READY order until assignment or cancellation.
CREATE TABLE IF NOT EXISTS jobs (
    order_id uuid PRIMARY KEY REFERENCES orders(id),
    run_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts int NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(run_at);

CREATE TABLE IF NOT EXISTS offers (
    id uuid PRIMARY KEY,
    order_id uuid NOT NULL REFERENCES orders(id),
    rider_id uuid NOT NULL,
    slot smallint NOT NULL,
    state text NOT NULL DEFAULT 'OPEN' CHECK
        (state IN ('OPEN','ASSIGNED','EXPIRED','COMPLETED','CANCELLED')),
    issued_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    expires_at timestamptz NOT NULL,
    accepted_at timestamptz,
    distance_m int NOT NULL,
    radius_m int NOT NULL,
    FOREIGN KEY (rider_id,slot) REFERENCES slots(rider_id,slot)
);
-- These constraints are the final arbiter even if concurrent workers see stale snapshots.
CREATE UNIQUE INDEX IF NOT EXISTS one_live_offer ON offers(order_id)
    WHERE state IN ('OPEN','ASSIGNED');
CREATE UNIQUE INDEX IF NOT EXISTS one_assignment_ever ON offers(order_id)
    WHERE accepted_at IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS one_load_per_slot ON offers(rider_id,slot)
    WHERE state IN ('OPEN','ASSIGNED');
CREATE INDEX IF NOT EXISTS attempts_by_order ON offers(order_id, rider_id, issued_at DESC);

-- Bounding box prefilter uses GiST. This is the exact great-circle filter and ordering.
CREATE OR REPLACE FUNCTION metres(a float8,b float8,c float8,d float8)
RETURNS float8 LANGUAGE SQL IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT 12742000.0 * asin(sqrt(least(1.0,
       sin(radians(c-a)/2)^2 + cos(radians(a))*cos(radians(c))*sin(radians(d-b)/2)^2)))
$$;
CREATE INDEX IF NOT EXISTS customer_active ON orders(customer_id,created_at DESC)
    WHERE status NOT IN ('CANCELLED','DELIVERED');
