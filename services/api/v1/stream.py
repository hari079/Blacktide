"""``WS /ws/v1/stream``: live vessel updates for a bbox (protocol in services/realtime/protocol.py)."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from services.api.v1.auth import Principal, TokenBucket, principal_from_token
from services.api.v1.config import get_api_settings
from services.api.v1.db import pool_connection
from services.realtime import protocol as p
from services.realtime.bus import (
    ALL_TOPICS,
    TOPIC_ANOMALY,
    TOPIC_INGESTION,
    TOPIC_POSITIONS,
    TOPIC_ZONE,
    Subscription,
    get_bus,
)
from services.realtime.feed import position_event
from services.realtime.session import StreamLimits, StreamState
from ship_analytics import metrics as prom
from ship_analytics.logging import get_logger

router = APIRouter(tags=["stream"])
logger = get_logger("api.stream")

LIMITS = StreamLimits()
MAX_CLIENT_MSG_BYTES = 16_384
_active = 0

SNAPSHOT_SQL = """
SELECT vl.mmsi, vl.lat, vl.lon, vl.sog_knots, vl.cog_degrees, vl.heading_degrees, vl.nav_status,
       vl.event_time, vl.suspect_jump, vl.source, v.vessel_class, v.name
FROM vessel_latest vl LEFT JOIN vessels v USING (mmsi)
WHERE vl.event_time > now() - make_interval(mins => %(mins)s)
  {bbox} {mmsi} {cls}
LIMIT 50000
"""


def active_connections() -> int:
    return _active


def _now() -> str:
    return datetime.now(UTC).isoformat()


async def load_snapshot_rows(sub: p.SubscribeMsg) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"mins": sub.filters.seen_within_minutes}
    bbox = mmsi = cls = ""
    if sub.bbox:
        (lat1, lon1), (lat2, lon2) = sub.bbox
        params.update(lat1=lat1, lat2=lat2, lon1=lon1, lon2=lon2)
        lon_cond = ("vl.lon BETWEEN %(lon1)s AND %(lon2)s" if lon1 <= lon2
                    else "(vl.lon >= %(lon1)s OR vl.lon <= %(lon2)s)")
        bbox = f"AND vl.lat BETWEEN %(lat1)s AND %(lat2)s AND {lon_cond}"
    if sub.filters.mmsi:
        mmsi = "AND vl.mmsi = ANY(%(mmsi_list)s)"
        params["mmsi_list"] = sub.filters.mmsi
    if sub.filters.class_:
        cls = "AND v.vessel_class = ANY(%(cls_list)s)"
        params["cls_list"] = sub.filters.class_
    async with pool_connection() as conn, conn.cursor() as cur:
        await cur.execute(SNAPSHOT_SQL.format(bbox=bbox, mmsi=mmsi, cls=cls), params)
        rows = await cur.fetchall()
    return [position_event(r) for r in rows]


class StreamConnection:
    def __init__(self, ws: WebSocket, principal: Principal, limits: StreamLimits) -> None:
        self.ws = ws
        self.principal = principal
        self.state = StreamState(limits)
        self.limits = limits
        self.send_lock = asyncio.Lock()
        self.state_lock = asyncio.Lock()
        self.last_client = time.monotonic()
        self.bucket = TokenBucket(rate=20, burst=40)
        self.last_status: tuple[str, float] | None = None
        self.sub: Subscription | None = None

    async def send(self, msg: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(msg, separators=(",", ":"), default=str))
        prom.counter("ws_messages_sent_total", labels={"type": msg["type"]})

    async def error(self, code: str, detail: str) -> None:
        await self.send({"type": "error", "code": code, "detail": detail})

    async def snapshot(self, sub: p.SubscribeMsg, reason: str) -> None:
        async with self.state_lock:
            rows = await load_snapshot_rows(sub)
            msg = self.state.snapshot(sub, rows, time.monotonic(), datetime.now(UTC), reason)
            await self.send(msg)

    # -- client -> server -------------------------------------------------------------
    async def reader(self) -> None:
        while True:
            raw = await self.ws.receive_text()
            self.last_client = time.monotonic()
            if len(raw) > MAX_CLIENT_MSG_BYTES:
                await self.error("message_too_large", f"max {MAX_CLIENT_MSG_BYTES} bytes")
                continue
            if not self.bucket.allow("c")[0]:
                await self.error("rate_limited", "max 20 messages/s")
                continue
            try:
                msg = p.client_message_adapter.validate_json(raw)
            except ValidationError as exc:
                await self.error("invalid_message", "; ".join(
                    f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:5]))
                continue
            if isinstance(msg, p.SubscribeMsg):
                await self.snapshot(msg, "subscribe")
            elif isinstance(msg, p.AuthMsg):
                await self.error("already_authenticated", "auth is only accepted as the first message")
            elif msg.type == "unsubscribe":
                async with self.state_lock:
                    self.state.unsubscribe()
            elif msg.type == "resync":
                if self.state.sub is None:
                    await self.error("not_subscribed", "send subscribe first")
                else:
                    await self.snapshot(self.state.sub, "resync")
            elif msg.type == "ping":
                await self.send({"type": "pong", "ts": _now()})
            # "pong" only refreshes last_client

    # -- server -> client -------------------------------------------------------------
    async def pump(self, sub: Subscription) -> None:
        next_flush = time.monotonic() + self.limits.batch_interval_s
        next_ping = time.monotonic() + self.limits.heartbeat_s
        while True:
            now = time.monotonic()
            item = await sub.get(timeout=max(0.0, min(next_flush, next_ping) - now))
            if sub.take_overflow():
                prom.counter("ws_overflow_resync_total")
                if self.state.sub is not None:
                    await self.snapshot(self.state.sub, "overflow")
                continue
            if item is not None:
                await self.handle_event(*item)
            now = time.monotonic()
            if now >= next_flush:
                async with self.state_lock:
                    delta = self.state.flush(now, datetime.now(UTC))
                if delta:
                    await self.send(delta)
                next_flush = now + self.limits.batch_interval_s
            if now >= next_ping:
                if now - self.last_client > self.limits.idle_timeout_s:
                    await self.ws.close(code=p.CLOSE_IDLE, reason="heartbeat timeout")
                    return
                await self.send({"type": "ping", "ts": _now()})
                next_ping = now + self.limits.heartbeat_s

    async def handle_event(self, topic: str, ev: dict[str, Any]) -> None:
        if topic == TOPIC_POSITIONS:
            async with self.state_lock:
                self.state.on_positions(ev["updates"])
        elif topic == TOPIC_ANOMALY:
            async with self.state_lock:
                relevant = self.state.on_anomaly(ev)
                seq = self.state.next_seq() if relevant else 0
            if relevant:
                await self.send({"type": "anomaly_created", "seq": seq, "ts": _now(), "anomaly": ev})
        elif topic == TOPIC_ZONE:
            async with self.state_lock:
                wanted = self.state.wants_zone_event(ev)
                seq = self.state.next_seq() if wanted else 0
            if wanted:
                await self.send({"type": "zone_event", "seq": seq, "ts": _now(), "event": ev})
        elif topic == TOPIC_INGESTION and self.state.sub is not None:
            now = time.monotonic()
            if self.last_status is None or self.last_status[0] != ev["status"] or now - self.last_status[1] > 60:
                self.last_status = (ev["status"], now)
                async with self.state_lock:
                    seq = self.state.next_seq()
                await self.send({"type": "ingestion_status", "seq": seq, "ts": _now(), **ev})

    async def run(self) -> None:
        """Reader and pump run in one anyio task group (Starlette is anyio-based), so a client
        disconnect or server shutdown cancels both cleanly without leaking CancelledError."""
        self.sub = get_bus().subscribe(*ALL_TOPICS, maxsize=500)
        await self.send(p.HelloMsg(server_time=_now(), subject=self.principal.subject,
                                   limits=self.limits.public()).model_dump())
        sub = self.sub
        try:
            async with anyio.create_task_group() as tg:
                async def guarded(coro_fn: Any) -> None:
                    try:
                        await coro_fn()
                    except WebSocketDisconnect:
                        pass
                    finally:
                        tg.cancel_scope.cancel()

                tg.start_soon(guarded, self.reader)
                tg.start_soon(guarded, lambda: self.pump(sub))
        finally:
            sub.close()


async def _authenticate(ws: WebSocket, token: str | None) -> Principal | None:
    settings = get_api_settings()
    if token is None and settings.auth_mode == "enabled":
        try:
            raw = await asyncio.wait_for(ws.receive_text(), timeout=5)
            msg = p.client_message_adapter.validate_json(raw)
        except TimeoutError:
            await ws.close(code=p.CLOSE_AUTH_TIMEOUT, reason="auth timeout")
            return None
        except (ValidationError, ValueError):
            await ws.close(code=p.CLOSE_UNAUTHORIZED, reason="first message must be auth")
            return None
        if not isinstance(msg, p.AuthMsg):
            await ws.close(code=p.CLOSE_UNAUTHORIZED, reason="first message must be auth")
            return None
        token = msg.token
    try:
        return principal_from_token(settings, token)
    except HTTPException:
        await ws.close(code=p.CLOSE_UNAUTHORIZED, reason="invalid or expired token")
        return None


@router.websocket("/ws/v1/stream")
async def stream(ws: WebSocket, token: str | None = None) -> None:
    """Live stream. Authenticate with ``?token=<access token>`` or, preferably (tokens in URLs
    end up in access logs), with ``{"type":"auth","token":"..."}`` as the first message."""
    global _active
    await ws.accept()
    if _active >= get_api_settings().ws_max_connections:
        await ws.close(code=p.CLOSE_TRY_LATER, reason="server at connection limit")
        return
    principal = await _authenticate(ws, token)
    if principal is None:
        return
    _active += 1
    prom.counter("ws_connections_total")
    try:
        await StreamConnection(ws, principal, LIMITS).run()
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.exception("stream connection failed")
        try:
            await ws.close(code=1011)
        except RuntimeError:
            pass
    finally:
        _active -= 1
