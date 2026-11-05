# AquaTrace API v1

Base path: `/api/v1`. Interactive docs: `/docs`. Machine-readable contract:
[`contracts/openapi.json`](../contracts/openapi.json). TypeScript types for the Bolt frontend:
[`contracts/api-types.ts`](../contracts/api-types.ts) (REST) and
[`contracts/stream-types.ts`](../contracts/stream-types.ts) (WebSocket). Regenerate all of them with
`python -m scripts.export_contracts` (CI: `--check`).

## Conventions

* **Envelope.** Every JSON response is `{"data": ..., "meta": {...}}`; lists add `next_cursor`.
* **Provenance.** `meta.source` is `aisstream` (received data), `derived` (computed here; `meta.method`
  and `meta.window` say how), `static` (open data such as ports) or `mixed`. `meta.data_age_seconds`
  measures from our own receive time. `meta.notes` holds caveats the UI should show (e.g. "illustrative image").
* **Unknown is null.** Nothing is guessed. A model that is not available answers with `available: false` and a reason, never placeholder data.
* **Coordinates.** Query `bbox` = `min_lat,min_lon,max_lat,max_lon` (same as `config/regions.yaml`).
  GeoJSON output uses `[lon, lat]`.
* **Pagination.** Cursor-based: pass `next_cursor` back as `cursor`. `null` means end.
* **Errors.** `{"error": "<code>", "detail": ..., "correlation_id": ...}` with codes
  `bad_request`, `unauthorized`, `forbidden`, `not_found`, `invalid_request`, `rate_limited` (with `Retry-After`).

## Auth

```http
POST /api/v1/auth/token     {"username": "...", "password": "..."}
→ {"access_token": "...", "refresh_token": "...", "token_type": "bearer", "expires_in": 900, "role": "viewer"}
POST /api/v1/auth/refresh   {"refresh_token": "..."}
GET  /api/v1/auth/me
```

Send `Authorization: Bearer <access_token>`. Roles: `viewer` (all GETs) < `analyst` (create zones,
investigations) < `admin` (non-user zone kinds). Create users with
`python -m services.api.v1.auth create-user alice --role analyst`. `SHIP_API_TOKEN` also works as an
`admin` service token. `AUTH_MODE=disabled` (local/dev/test only) makes every caller admin.
Rate limit: token bucket per principal (`RATE_LIMIT_PER_S`, `RATE_LIMIT_BURST`).

Public (no token): `/api/v1/health`, `/api/v1/health/ingestion`, `/api/v1/assets/*` (images are loaded by
`<img>` tags, which cannot send bearer tokens).

## Endpoints

| Method & path | Purpose |
|:---|:---|
| `GET /vessels` | Map/table list. Filters: `bbox`, `type` (AIS code, repeatable), `class`, `flag`, `min_sog`, `max_sog`, `nav_status`, `seen_within_minutes` (default 60), `q`, `has_anomaly`; `sort` = `-last_seen`\|`last_seen`\|`mmsi`\|`-sog`\|`sog`\|`name`; `limit` ≤ 1000 |
| `GET /vessels/{mmsi}` | Profile: identity, flag, type/class, dimensions, position, kinematics, destination/ETA, photo, `information_level`, public info, risk summary, data-quality score |
| `GET /vessels/{mmsi}/track?from&to&simplify&tolerance_m&max_points` | GeoJSON LineString; `properties.points[i]` (t, sog, cog) aligns with `coordinates[i]` |
| `GET /vessels/{mmsi}/history?from&to&cursor` | Raw positions, newest first, with `suspect_jump`, `is_late`, `received_at` |
| `GET /vessels/{mmsi}/static-history` | Broadcast identity/voyage changes with `changed_fields` |
| `GET /vessels/{mmsi}/analytics?window=1h\|6h\|24h\|7d\|30d` | Distance, speeds, histogram, time by nav state, stops, port calls, anchorage dwell, AIS gaps, course changes, straightness, loitering, destination changes, completeness. Every event carries evidence fixes. 7d/30d use one fix per minute. Cached 5 min (`refresh=true` bypasses) |
| `GET /vessels/{mmsi}/predict?horizon_minutes&step_minutes` | Dead-reckoning baseline + uncertainty cone (`available:false` + `reason` when the fix is stale/incomplete) |
| `GET /vessels/{mmsi}/anomalies` | Stored anomalies for the vessel |
| `GET /vessels/{mmsi}/similar` | Behavioural neighbours of the last 30 min within the vessel's class cohort (HNSW, Phase 7) |
| `GET /vessels/{mmsi}/risk` | Fused 0–1 risk with NOMINAL/WARNING/CRITICAL and itemised contributions (Phase 7) |
| `GET /vessels/compare?mmsi=A&mmsi=B[&mmsi=C]&window` | Side-by-side metrics + tracks, speed series on a common axis, per-pair closest approach, encounters (< 1 nm), rendezvous (< 0.5 nm, both < 3 kn, ≥ 30 min, outside ports), CPA/TCPA now |
| `GET /fleet/summary?bbox&window` | Active vessels, msgs/min, mean SOG, class breakdown, anomaly counts, top destinations, coverage by region, ingestion status |
| `GET /fleet/density?bbox&resolution&window` | GeoJSON grid (0.1/0.25/0.5/1°) from TimescaleDB continuous aggregates |
| `GET /ports?bbox&q`, `GET /ports/{id}`, `GET /ports/{id}/activity?window` | Ports (Natural Earth, public domain; 3 km buffers); inside now, congestion, visits, arrivals/departures, dwell |
| `GET /zones`, `POST /zones`, `GET /zones/{id}/events?window` | Geofences (GeoJSON Polygon/MultiPolygon, `alert_rules`); entry/exit events with before/after fixes |
| `GET /anomalies?type&severity&status&since&until&bbox&mmsi`, `GET /anomalies/{id}` | Anomaly feed with evidence (detector arrives in Phase 6) |
| `GET /search?q=` | Vessels by name / MMSI / IMO / call sign / destination (trigram), plus ports (exact port names rank first) |
| `POST /investigations[?wait=true]`, `GET /investigations[/{id}]`, `GET /investigations/{id}/export?format=json\|pdf` | Grounded investigation reports; every claim independently re-verified; export only when validated (Phase 8, see docs/INVESTIGATIONS.md) |
| `GET /models`, `GET /models/{name}`, `GET /fleet/lanes` | Model cards and learned lanes (Phase 7, see docs/ML.md) |
| `GET /health`, `GET /health/ingestion` | Liveness; ingestion rates, rejects, queue, reconnects, active vessels |
| `GET /assets/silhouettes/{class}.svg`, `/assets/photos/{file}`, `/assets/photo-cache/{file}` | Images |
| `WS /ws/v1/stream` | Live updates; see below |

Prometheus metrics stay at `GET /metrics`.

## Live stream: `WS /ws/v1/stream` (Phase 5)

Protocol `aquatrace.stream.v1`; types in `contracts/stream-types.ts` (`ClientMessage`, `ServerMessage`).

**Auth.** Preferred: connect without a query string and send `{"type":"auth","token":"<access token>"}` as the
first message within 5 s (query-string tokens end up in proxy and access logs). `?token=<access token>` is also
accepted. Close codes: **4401** bad token or missing auth, **4408** auth timeout, **4000** heartbeat timeout,
**1013** server at `WS_MAX_CONNECTIONS`.

**Flow.**

```jsonc
// server, after auth
{"type":"hello","protocol":"aquatrace.stream.v1","subject":"viewer1","limits":{"min_update_interval_s":2,
  "batch_interval_s":1,"max_updates_per_delta":1000,"max_vessels_before_clustering":3000,
  "cluster_below_zoom":7,"heartbeat_s":20,"idle_timeout_s":75}}
// client (send again at any time to change bbox / filters / zoom)
{"type":"subscribe","bbox":[[48.5,-6.0],[51.6,2.6]],"filters":{"class":["tanker"],"mmsi":[],
  "seen_within_minutes":30},"zoom":9}
// server
{"type":"snapshot","seq":1,"reason":"subscribe","mode":"vessels","vessels":[{"mmsi":352583000,"lat":49.6,
  "lon":-0.33,"sog":12.4,"cog":315.2,"heading":318,"nav_status":0,"event_time":"...","vessel_class":"cargo",
  "name":"HERAKLITOS","suspect_jump":false}],"clusters":[],"total":512,"source":"aisstream"}
{"type":"delta","seq":2,"ts":"...","updates":[...],"removed":[235118697],"anomalies":[],"clusters":null,"pending":0}
{"type":"anomaly_created","seq":3,"ts":"...","anomaly":{...full record with evidence...}}
{"type":"zone_event","seq":4,"ts":"...","event":{"zone_id":3,"zone_name":"Solent","mmsi":235076854,"type":"exit",
  "before":{...},"after":{...}}}
{"type":"ingestion_status","seq":5,"ts":"...","status":"ok","instances":[...]}
{"type":"ping","ts":"..."}   // reply {"type":"pong"}; any client message counts as alive
```

* **bbox** is `[[lat_sw, lon_sw], [lat_ne, lon_ne]]`; `lon_sw > lon_ne` crosses the antimeridian. Omit it to
  stream globally (combine with `filters.mmsi` or a low zoom).
* **Throttling.** Updates are coalesced per vessel (latest wins), sent at most every 2 s per vessel, batched
  every 1 s, at most 1000 vessels per delta (`pending` says how many are held for the next one).
* **Clusters.** With `zoom < 7` or more than 3000 matching vessels, the snapshot has `mode:"clusters"`, and deltas
  carry a full `clusters` replacement (grid cells with `count` and `classes`) at most every 5 s instead of
  per-vessel updates.
* **removed** lists vessels that left the bbox, stopped matching, or went stale (`seen_within_minutes`).
* **seq** increases by exactly 1 per message that carries one. On a gap, or after reconnecting, send
  `{"type":"resync"}` for a fresh snapshot. A client that falls behind gets a new snapshot with
  `reason:"overflow"` instead of a backlog.
* Other client messages: `unsubscribe`, `resync`, `ping`. Invalid messages get
  `{"type":"error","code":"invalid_message"}`. Clients are limited to 20 messages/s.

**How it works.** Ingestion is a separate process. Each API process polls `vessel_latest.updated_at` once a
second, with a 10 s overlap and per-vessel de-dupe so late-committing batches are not missed. It derives zone
entries and exits, then publishes onto an in-process `EventBus` (`services/realtime/bus.py`:
`publish(topic, event)` / `subscribe(*topics)`). Moving to Redis or Kafka means implementing those two methods.
End-to-end latency is ingestion flush (≤ 1 s) + poll (≤ 1 s) + batch (≤ 1 s).

**Load test** (`python -m scripts.ws_load --clients 200 --seconds 60`, live English Channel feed, one API
process on a laptop): 200/200 clients OK, snapshot p50 257 ms / p95 351 ms, 10,427 deltas delivered, 0 seq gaps,
0 errors, REST `/vessels` p95 98 ms during the run, ingestion queue depth 0. Message volume was set by
AISStream's real rate (a few vessel updates per second for this box), not by a synthetic 1,500 msg/s feed.

## Photos and enrichment (Phase 3)

`photo` is always present: `{url, thumbnail_url, source, license, attribution, is_placeholder, verified, source_page}`.

1. Operator photos: `data/photos/{imo|mmsi}.jpg|png|webp`, optional sidecar `{imo|mmsi}.json`
   `{"license": "...", "attribution": "..."}`. Highest priority, picked up immediately.
2. Wikimedia Commons via Wikidata, matched **by IMO only** (unique, so `verified: true`). License and
   attribution are passed through; the UI must display them. Run `python -m enrich` (worker, about 1 req/s, records
   every attempt, retries "not found" after 30 days, circuit breaker on errors). The thumbnail is cached locally.
3. Otherwise a type silhouette with `is_placeholder: true`. Show it as "illustrative image".

MarineTraffic/VesselFinder are not scraped (terms of service). Naval/law-enforcement vessels get
`information_level: "limited"`: only broadcast data plus public Wikidata facts (class, pennant number).

Ports: `python -m enrich.seed_ports` loads Natural Earth 10m ports (1,073 ports).

## Example (trimmed, live data 2026-11-04)

```http
GET /api/v1/vessels?class=cargo&limit=1
```
```json
{"data": [{"mmsi": 352583000, "name": "HERAKLITOS", "imo": 9422794, "call_sign": "3FAZ4",
  "vessel_class": "cargo", "ship_type_code": 70, "flag_iso2": "PA", "lat": 49.600272, "lon": -0.328802,
  "sog_knots": 12.4, "cog_degrees": 315.2, "heading_degrees": 318, "nav_status": 0,
  "nav_status_label": "Under way using engine", "event_time": "2026-11-04T19:00:05.459035Z",
  "received_at": "2026-11-04T18:59:59.966128Z", "region": "english_channel", "suspect_jump": false,
  "has_open_anomaly": false, "source": "aisstream"}],
 "next_cursor": "WyIyMDI2LTExLTA0VDE5OjAwOjA1LjQ1OTAzNSswMDowMCIsIDM1MjU4MzAwMF0",
 "meta": {"source": "aisstream", "generated_at": "2026-11-04T19:01:10Z", "data_age_seconds": 70.1,
          "method": null, "window": null, "notes": []}}
```

```http
GET /api/v1/vessels/232027481   → data.photo
```
```json
{"url": "https://upload.wikimedia.org/wikipedia/commons/2/2c/CEMEX_GO_INNOVATION.jpg",
 "thumbnail_url": "http://localhost:8000/api/v1/assets/photo-cache/232027481_a88e01ab1f.jpg",
 "source": "wikimedia_commons", "license": "CC BY 4.0",
 "attribution": "John K Thorne / https://www.flickr.com/photos/seattlecamera/55185973423/",
 "is_placeholder": false, "verified": true,
 "source_page": "https://commons.wikimedia.org/wiki/File:CEMEX_GO_INNOVATION.jpg"}
```

## Connecting the Bolt frontend

Bolt runs in a browser sandbox and cannot reach `localhost`. Expose the API over HTTPS:

```bash
cloudflared tunnel --url http://localhost:8000
```

This prints an `https://<random>.trycloudflare.com` URL. Then:

* API side: `CORS_ORIGINS=https://<your-bolt-app-origin>` and restart the API.
* Frontend env: `VITE_API_BASE_URL=https://<random>.trycloudflare.com` and
  `VITE_WS_URL=wss://<random>.trycloudflare.com/ws/v1/stream`.
* Give the frontend a `viewer` account (`create-user`), not the service token.

For something permanent, deploy the compose stack to a VM or to Fly/Render/Railway, with a managed
TimescaleDB (Timescale Cloud). Note that any non-local `ENVIRONMENT` makes the existing settings validator
(`src/ship_analytics/config.py`) require Kafka SSL/SASL and verified Postgres TLS, so set those too.
