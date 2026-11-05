"""In-memory spatial index of ports and anchorage/port zones (shapely STRtree)."""

from __future__ import annotations

from typing import Any

import psycopg
from shapely import STRtree
from shapely.geometry import Point, shape


class PlaceIndex:
    def __init__(self, places: list[dict[str, Any]]) -> None:
        """``places``: dicts with src ('ports'|'zones'), id, name, kind ('port'|'anchorage'), country, geometry."""
        self.places = places
        self.geoms = [shape(p["geometry"]) for p in places]
        self.tree = STRtree(self.geoms) if self.geoms else None

    @classmethod
    async def load(cls, conn: psycopg.AsyncConnection[Any]) -> PlaceIndex:
        cur = await conn.execute("""
            SELECT 'ports' AS src, 'port' AS kind, id, name, country, ST_AsGeoJSON(geom)::json AS geometry
            FROM ports WHERE geom IS NOT NULL
            UNION ALL
            SELECT 'zones', kind, id, name, NULL, ST_AsGeoJSON(geom)::json FROM zones
            WHERE kind IN ('port', 'anchorage')
        """)
        cols = [d.name for d in cur.description or []]
        rows = [r if isinstance(r, dict) else dict(zip(cols, r, strict=True)) for r in await cur.fetchall()]
        return cls(rows)

    def _hits(self, lat: float, lon: float) -> list[int]:
        if self.tree is None:
            return []
        pt = Point(lon, lat)
        return [int(i) for i in self.tree.query(pt, predicate="intersects")]

    def lookup(self, lat: float, lon: float, kinds: tuple[str, ...] = ("port", "anchorage")) -> dict[str, Any] | None:
        """Smallest matching place (anchorages win over the enclosing port area)."""
        hits = [i for i in self._hits(lat, lon) if self.places[i]["kind"] in kinds]
        if not hits:
            return None
        i = min(hits, key=lambda k: (self.places[k]["kind"] != "anchorage", self.geoms[k].area))
        p = self.places[i]
        return {"kind": p["kind"], "id": p["id"], "name": p["name"], "country": p.get("country")}

    def port(self, lat: float, lon: float) -> dict[str, Any] | None:
        """Smallest row of the ``ports`` table covering the point (port_calls reference ports.id)."""
        hits = [i for i in self._hits(lat, lon) if self.places[i].get("src", "ports") == "ports"]
        if not hits:
            return None
        p = self.places[min(hits, key=lambda k: self.geoms[k].area)]
        return {"id": p["id"], "name": p["name"], "country": p.get("country")}

    def anchorage(self, lat: float, lon: float) -> dict[str, Any] | None:
        return self.lookup(lat, lon, ("anchorage",))
