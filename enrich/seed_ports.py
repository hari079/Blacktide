"""Seed ``ports`` from open data, with provenance.

Default source: Natural Earth 1:10m ports (public domain), point features. A port
area polygon is built as a geodesic buffer (``--radius-km``, default 3 km) around
each point; the method is recorded in ``source_ref`` so analytics can state it.

    python -m enrich.seed_ports                       # download Natural Earth
    python -m enrich.seed_ports --file ports.geojson  # any GeoJSON points/polygons

GeoJSON properties used when present: ``name``, ``country``, ``unlocode``.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import httpx
import psycopg

from enrich.worker import EnrichSettings

NATURAL_EARTH_URL = (
    "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/v5.1.2/geojson/ne_10m_ports.geojson"
)

UPSERT = """
INSERT INTO ports (name, country, unlocode, geom, center, source, source_ref, license)
SELECT %(name)s, %(country)s, %(unlocode)s,
       CASE WHEN GeometryType(g) IN ('POLYGON', 'MULTIPOLYGON')
            THEN ST_Multi(g)::geography
            ELSE ST_Multi(ST_Buffer(ST_Centroid(g)::geography, %(radius_m)s)::geometry)::geography END,
       ST_Centroid(g)::geography, %(source)s, %(source_ref)s, %(license)s
FROM (SELECT ST_SetSRID(ST_GeomFromGeoJSON(%(geometry)s), 4326) AS g) s
WHERE NOT EXISTS (
    SELECT 1 FROM ports p WHERE p.source = %(source)s AND p.name = %(name)s
      AND ST_DWithin(p.center, ST_Centroid(s.g)::geography, 1000))
"""


def features(doc: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for f in doc.get("features", []):
        props = f.get("properties") or {}
        name = props.get("name") or props.get("NAME")
        if not name or not f.get("geometry"):
            continue
        out.append({"name": str(name).strip(), "country": props.get("country"),
                    "unlocode": props.get("unlocode") or None, "geometry": json.dumps(f["geometry"])})
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--file", type=Path)
    parser.add_argument("--url", default=NATURAL_EARTH_URL)
    parser.add_argument("--source", default="natural_earth_10m_ports")
    parser.add_argument("--license", default="Public domain (Natural Earth)")
    parser.add_argument("--radius-km", type=float, default=3.0)
    args = parser.parse_args(argv)

    if args.file:
        doc = json.loads(args.file.read_text(encoding="utf-8"))
        ref = str(args.file)
    else:
        resp = httpx.get(args.url, timeout=60, follow_redirects=True,
                         headers={"User-Agent": EnrichSettings().user_agent})
        resp.raise_for_status()
        doc = resp.json()
        ref = args.url
    rows = features(doc)
    method = f"{ref}; point buffered {args.radius_km:g} km (geodesic)"
    with psycopg.connect(EnrichSettings().database_url, autocommit=True) as conn, conn.cursor() as cur:
        inserted = 0
        for row in rows:
            cur.execute(UPSERT, {**row, "radius_m": args.radius_km * 1000, "source": args.source,
                                 "source_ref": method, "license": args.license})
            inserted += cur.rowcount
    print(f"{len(rows)} features read, {inserted} ports inserted from {ref}")


if __name__ == "__main__":
    main()
