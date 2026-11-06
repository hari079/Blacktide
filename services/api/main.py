"""Production entry point: the ``/api/v1`` app plus request tracing and Prometheus metrics."""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Callable

from fastapi import Request, Response
from fastapi.responses import PlainTextResponse

from services.api.v1.app import create_app
from ship_analytics.logging import configure_logging, get_logger, set_correlation_id
from ship_analytics.metrics import histogram, render

configure_logging(os.environ.get("SHIP_LOG_LEVEL", "INFO"))
logger = get_logger("api")

app = create_app()


@app.middleware("http")
async def request_context(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    """Attach a correlation id to every request, its logs and its response."""
    cid = request.headers.get("x-correlation-id") or uuid.uuid4().hex
    set_correlation_id(cid)
    response = await call_next(request)
    response.headers["X-Correlation-ID"] = cid
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/metrics", include_in_schema=False)
async def metrics() -> PlainTextResponse:
    """Prometheus text format."""
    from services.realtime.kafka_feed import latency

    summary = latency.summary()
    if summary["p95_ms"] is not None:
        histogram("position_latency_p95_ms", summary["p95_ms"])
    return PlainTextResponse(render(), media_type="text/plain")
