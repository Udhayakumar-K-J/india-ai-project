"""Issue a short-lived administrator token from a trusted server terminal."""

import asyncio
from uuid import uuid4

from psycopg import AsyncConnection

from .auth import issue
from .config import Settings
from .db import SCHEMA


async def main():
    cfg = Settings.load()
    uid = uuid4()
    async with await AsyncConnection.connect(cfg.database_url) as conn:
        await conn.execute(SCHEMA)
        await conn.execute("INSERT INTO actors(id,role) VALUES (%s,'admin')", (uid,))
    print(issue(cfg, uid, "admin"))


if __name__ == "__main__":
    asyncio.run(main())
