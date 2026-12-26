import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse

from . import actors, orders, payments, riders, support, tracking
from .auth import RateLimiter
from .config import Settings
from .db import SCHEMA, make_pool, one
from .dispatch import worker
from .errors import ErrorResponse, Problem, install_errors
from .models import Webhook


def create_app(settings: Settings | None = None):
    @asynccontextmanager
    async def lifespan(app):
        s = app.state
        s.cfg = settings or Settings.load()
        s.pool = make_pool(s.cfg)
        s.wakeup = asyncio.Event()
        s.hub = tracking.Hub()
        s.limiter = RateLimiter()
        tasks = []
        try:
            await s.pool.open(wait=True, timeout=15)
            async with s.pool.connection() as conn:
                await conn.execute(SCHEMA)
            tasks.append(asyncio.create_task(s.hub.listen(s.cfg.database_url)))
            await asyncio.wait_for(s.hub.ready.wait(), 10)
            for _ in range(s.cfg.workers):
                tasks.append(asyncio.create_task(worker(s.pool, s.cfg, s.wakeup)))
            yield
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await s.pool.close()

    app = FastAPI(
        title="Tomato Live",
        version="1.0.0",
        lifespan=lifespan,
        description="Order dispatch and live tracking. Money is in integer minor units. Use the Authorize button with a raw actor JWT.",
        responses={
            status: {"model": ErrorResponse} for status in (401, 403, 404, 409, 422, 429, 500)
        },
    )
    install_errors(app)
    for module in (actors, orders, payments, riders, tracking, support):
        app.include_router(module.router, prefix="/api")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    async def home():
        return RedirectResponse(url="/docs")

    @app.get("/health", tags=["Operations"])
    async def health(request: Request):
        state = request.app.state
        async with state.pool.connection() as conn:
            await one(conn, "SELECT 1")
        if not state.hub.ready.is_set():
            raise Problem(503, "listener_down", "Tracking listener reconnecting")
        return {"status": "ok", "dispatch_workers": state.cfg.workers}

    # The webhook consumes raw bytes before parsing. Still document its full input model.
    original = app.openapi

    def schema():
        doc = original()
        components = doc["components"]["schemas"]
        if "Webhook" not in components:
            model = Webhook.model_json_schema(ref_template="#/components/schemas/{model}")
            components.update(model.pop("$defs", {}))
            components["Webhook"] = model
        return doc

    app.openapi = schema
    return app


app = create_app()
