from pathlib import Path

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

SCHEMA = Path(__file__).with_name("schema.sql").read_text(encoding="utf8")


def make_pool(settings):
    return AsyncConnectionPool(
        settings.database_url,
        min_size=2,
        max_size=settings.pool_size,
        open=False,
        kwargs={"row_factory": dict_row, "prepare_threshold": None},
        timeout=5,
    )


async def one(conn, sql, params=()):
    return await (await conn.execute(sql, params)).fetchone()


async def all_rows(conn, sql, params=()):
    return await (await conn.execute(sql, params)).fetchall()


async def record(conn, order_id, kind, actor_id=None):
    await conn.execute(
        "INSERT INTO order_history(order_id,kind,actor_id) VALUES (%s,%s,%s)",
        (order_id, kind, actor_id),
    )
    # Delivery happens only after commit. The payload contains no coordinates or JWTs.
    await conn.execute("SELECT pg_notify('tracking', %s)", (str(order_id),))


async def notify_route(conn, rider_id):
    # A change to one member of a batch may also change the other ETA.
    await conn.execute(
        """SELECT pg_notify('tracking',order_id::text) FROM offers
                         WHERE rider_id=%s AND state='ASSIGNED'""",
        (rider_id,),
    )
