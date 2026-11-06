"""Load test and end-to-end latency probe for ``WS /ws/v1/stream``.

    python -m scripts.ws_load --clients 200 --seconds 60 --token $SHIP_API_TOKEN

Each client authenticates (first-message auth), subscribes to a bbox and consumes
the stream. Reports snapshot latency, position latency (AISStream socket to this client, same
machine clock), message/byte rates, seq gaps, errors, and REST latency while the sockets are open.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from typing import Any

import httpx
from websockets.asyncio.client import connect


class ClientStats:
    def __init__(self) -> None:
        self.types: Counter[str] = Counter()
        self.bytes = 0
        self.snapshot_ms: float | None = None
        self.position_ms: list[float] = []
        self.gaps = 0
        self.errors: list[str] = []
        self.last_seq = 0
        self.updates = 0


async def client(url: str, token: str, bbox: list[list[float]], zoom: float, seconds: float,
                 stats: ClientStats) -> None:
    try:
        async with connect(url, max_size=2**24, open_timeout=30) as ws:
            await ws.send(json.dumps({"type": "auth", "token": token}))
            hello = json.loads(await ws.recv())
            if hello.get("type") != "hello":
                stats.errors.append(f"no hello: {hello}")
                return
            t0 = time.perf_counter()
            await ws.send(json.dumps({"type": "subscribe", "bbox": bbox, "zoom": zoom}))
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - time.monotonic()))
                except TimeoutError:
                    break
                stats.bytes += len(raw)
                msg: dict[str, Any] = json.loads(raw)
                t = msg["type"]
                stats.types[t] += 1
                if t == "snapshot" and stats.snapshot_ms is None:
                    stats.snapshot_ms = (time.perf_counter() - t0) * 1000
                if t == "ping":
                    await ws.send('{"type":"pong"}')
                if "seq" in msg:
                    if t != "snapshot" and msg["seq"] != stats.last_seq + 1:
                        stats.gaps += 1
                    stats.last_seq = msg["seq"]
                if t == "delta":
                    stats.updates += len(msg["updates"])
                    now = datetime.now(UTC)
                    for update in msg["updates"]:
                        if update.get("received_at"):
                            sent = datetime.fromisoformat(update["received_at"])
                            stats.position_ms.append((now - sent).total_seconds() * 1000)
                if t == "error":
                    stats.errors.append(msg["code"])
    except Exception as exc:  # report, don't crash the run
        stats.errors.append(f"{type(exc).__name__}: {exc}")


async def probe_rest(base: str, token: str, seconds: float) -> list[float]:
    timings: list[float] = []
    end = time.monotonic() + seconds
    async with httpx.AsyncClient(base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=30) as c:
        while time.monotonic() < end:
            t = time.perf_counter()
            r = await c.get("/api/v1/vessels", params={"limit": 50})
            if r.status_code == 200:
                timings.append((time.perf_counter() - t) * 1000)
            await asyncio.sleep(1)
    return timings


def pct(values: list[float], q: float) -> float:
    s = sorted(values)
    return round(s[min(len(s) - 1, int(len(s) * q))], 1) if s else float("nan")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://localhost:8000")
    ap.add_argument("--clients", type=int, default=200)
    ap.add_argument("--seconds", type=float, default=60)
    ap.add_argument("--token", default=os.environ.get("SHIP_API_TOKEN"))
    ap.add_argument("--bbox", default="48.5,-6.0,51.6,2.6", help="min_lat,min_lon,max_lat,max_lon")
    ap.add_argument("--zoom", type=float, default=9)
    ap.add_argument("--ramp", type=float, default=5.0, help="seconds to open all connections")
    a = ap.parse_args()
    if not a.token:
        sys.exit("pass --token or set SHIP_API_TOKEN")
    la, lo, la2, lo2 = (float(x) for x in a.bbox.split(","))
    url = a.base.replace("http", "ws", 1) + "/ws/v1/stream"
    stats = [ClientStats() for _ in range(a.clients)]

    async def staggered(i: int) -> None:
        await asyncio.sleep(a.ramp * i / a.clients)
        await client(url, a.token, [[la, lo], [la2, lo2]], a.zoom, a.seconds, stats[i])

    started = time.monotonic()
    rest_task = asyncio.create_task(probe_rest(a.base, a.token, a.seconds))
    await asyncio.gather(*(staggered(i) for i in range(a.clients)))
    rest = await rest_task
    elapsed = time.monotonic() - started

    types: Counter[str] = Counter()
    for s in stats:
        types.update(s.types)
    snaps = [s.snapshot_ms for s in stats if s.snapshot_ms is not None]
    positions = [ms for s in stats for ms in s.position_ms]
    errors = Counter(e for s in stats for e in s.errors)
    ok = sum(1 for s in stats if s.snapshot_ms is not None and not s.errors)
    report = {
        "clients": a.clients, "seconds": round(elapsed, 1), "clients_ok": ok,
        "snapshot_ms": {"p50": pct(snaps, 0.5), "p95": pct(snaps, 0.95), "max": pct(snaps, 1.0)},
        "position_latency_ms": {"n": len(positions), "p50": pct(positions, 0.5), "p95": pct(positions, 0.95),
                                "p99": pct(positions, 0.99)},
        "messages": dict(types),
        "updates_per_client": round(statistics.fmean(s.updates for s in stats), 1),
        "mb_received_total": round(sum(s.bytes for s in stats) / 1e6, 2),
        "seq_gaps": sum(s.gaps for s in stats),
        "errors": dict(errors.most_common(5)),
        "rest_vessels_ms_during_load": {"n": len(rest), "p50": pct(rest, 0.5), "p95": pct(rest, 0.95)},
    }
    print(json.dumps(report, indent=1))
    if ok < a.clients or report["seq_gaps"]:
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
