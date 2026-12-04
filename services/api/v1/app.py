"""Wire the ``/api/v1`` routers, CORS and error format into a FastAPI app."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from services.api.v1 import (
    agents,
    auth,
    fleet,
    health,
    investigations,
    misc,
    ml,
    places,
    stream,
    vessels,
)
from services.api.v1.config import get_api_settings
from services.api.v1.db import close_pool, open_pool
from services.realtime.bus import get_bus
from services.realtime.feed import DbChangeFeed
from services.realtime.kafka_feed import KafkaPositionFeed
from ship_analytics.kafka import get_kafka_settings
from ship_analytics.logging import get_correlation_id

V1_PREFIX = "/api/v1"
ROUTERS = (health.router, auth.router, ml.router, vessels.router, fleet.router, places.router, misc.router, misc.assets,
           stream.router, investigations.router, agents.router)

_CODES = {400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found", 422: "invalid_request",
          429: "rate_limited", 501: "not_implemented", 503: "unavailable"}


def is_v1(request: Request) -> bool:
    return request.url.path.startswith(V1_PREFIX)


def v1_http_error(request: Request, exc: HTTPException) -> JSONResponse:
    """Our HTTPException details are written for clients; 5xx details are still hidden."""
    detail = exc.detail if exc.status_code < 500 or exc.status_code == 503 else None
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": _CODES.get(exc.status_code, "error"), "detail": detail,
                 "correlation_id": get_correlation_id()},
        headers=getattr(exc, "headers", None),
    )


def v1_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    fields = [{"loc": list(e.get("loc", ())), "msg": e.get("msg")} for e in exc.errors()[:20]]
    return JSONResponse(status_code=422, content={
        "error": "invalid_request", "detail": fields, "correlation_id": get_correlation_id()})


def add_cors(app: FastAPI) -> None:
    origins = get_api_settings().cors_origin_list
    if origins:
        app.add_middleware(
            CORSMiddleware, allow_origins=origins, allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type",
                                                                     "X-Correlation-ID"],
            expose_headers=["X-Correlation-ID", "Retry-After"], max_age=600,
        )


def register(app: FastAPI) -> None:
    for r in ROUTERS:
        app.include_router(r)


@asynccontextmanager
async def pool_lifespan() -> AsyncIterator[None]:
    """DB pool + (optionally) the realtime change feed that drives WS /ws/v1/stream."""
    await open_pool()
    settings = get_api_settings()
    stop = asyncio.Event()
    tasks: list[asyncio.Task[None]] = []
    if settings.realtime_feed:
        kafka = settings.realtime_source == "kafka"
        feed = DbChangeFeed(settings.database_url, get_bus(), positions=not kafka)
        tasks.append(asyncio.create_task(feed.run(stop), name="realtime-feed"))
        if kafka:
            positions = KafkaPositionFeed(get_kafka_settings(), settings.database_url, get_bus(), feed.zones)
            tasks.append(asyncio.create_task(positions.run(stop), name="kafka-positions"))
    if settings.agent_triggers:
        try:
            from investigation.triggers import TriggerService

            service = TriggerService(settings.database_url, get_bus())
            tasks.append(asyncio.create_task(service.run(stop), name="agent-triggers"))
        except Exception as exc:  # no signing secret: investigations still work, data agents stay passive
            logging.getLogger("api").warning("agent triggers disabled: %s", exc)
    try:
        yield
    finally:
        stop.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        await close_pool()


def create_app() -> FastAPI:
    """The v1 application; ``services.api.main`` adds tracing and metrics on top."""

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with pool_lifespan():
            yield

    app = FastAPI(title="AquaTrace API", version="1.0.0", lifespan=lifespan)
    register(app)
    app.add_exception_handler(HTTPException, v1_http_error)  # type: ignore[arg-type]
    app.add_exception_handler(RequestValidationError, v1_validation_error)  # type: ignore[arg-type]
    add_cors(app)
    return app
