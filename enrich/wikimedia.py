"""Wikidata / Wikimedia Commons photo provider.

Lookup is by IMO number (Wikidata property P458), which is a unique identifier,
so matches are ``verified=true``. Name-based lookup is off by default because
ship names are not unique; when enabled (``PHOTO_NAME_LOOKUP=true``) it only
accepts a single exact-label ship item whose IMO does not contradict ours, and
the result is marked ``verified=false``.

Wikimedia requires a descriptive User-Agent; set ``PHOTO_USER_AGENT`` to include
an operator contact URL or address.
"""

from __future__ import annotations

import re
from html import unescape
from typing import Any
from urllib.parse import unquote

import httpx

from enrich.photos import PhotoCandidate, VesselRef

SPARQL_URL = "https://query.wikidata.org/sparql"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

IMO_QUERY = """
SELECT ?item ?itemLabel ?image ?classLabel ?pennant WHERE {
  ?item wdt:P458 "%s" .
  OPTIONAL { ?item wdt:P18 ?image }
  OPTIONAL { ?item wdt:P289 ?class }
  OPTIONAL { ?item wdt:P879 ?pennant }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
}
"""

NAME_QUERY = """
SELECT ?item ?itemLabel ?image ?imo ?classLabel ?pennant WHERE {
  ?item rdfs:label "%s"@en ; wdt:P31/wdt:P279* wd:Q11446 .
  OPTIONAL { ?item wdt:P18 ?image }
  OPTIONAL { ?item wdt:P458 ?imo }
  OPTIONAL { ?item wdt:P289 ?class }
  OPTIONAL { ?item wdt:P879 ?pennant }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en". }
} LIMIT 5
"""

_TAGS = re.compile(r"<[^>]+>")


def strip_html(value: str | None) -> str | None:
    if not value:
        return None
    text = " ".join(unescape(_TAGS.sub("", value)).split())
    return text or None


def commons_file_name(image_url: str) -> str:
    """``.../Special:FilePath/Foo%20bar.jpg`` -> ``Foo bar.jpg``."""
    return unquote(image_url.rsplit("/", 1)[-1]).replace("_", " ")


def _val(binding: dict[str, Any], key: str) -> str | None:
    v = binding.get(key, {}).get("value")
    return str(v) if v is not None else None


def parse_bindings(data: dict[str, Any]) -> list[dict[str, str | None]]:
    rows = []
    for b in data.get("results", {}).get("bindings", []):
        rows.append({k: _val(b, k) for k in ("item", "itemLabel", "image", "imo", "classLabel", "pennant")})
    return rows


def public_info_from(rows: list[dict[str, str | None]]) -> dict[str, Any] | None:
    if not rows:
        return None
    first = rows[0]
    label = first["itemLabel"]
    if label and re.fullmatch(r"Q\d+", label):
        label = None  # no English label: Wikidata echoes the item id
    info = {
        "wikidata_id": (first["item"] or "").rsplit("/", 1)[-1] or None,
        "wikidata_label": label,
        "vessel_class_name": first["classLabel"],
        "pennant_number": first["pennant"],
        "source": "wikidata",
        "license": "CC0-1.0",
    }
    return {k: v for k, v in info.items() if v}


class WikimediaProvider:
    name = "wikimedia"

    def __init__(self, client: httpx.AsyncClient, *, name_lookup: bool = False, thumb_width: int = 480) -> None:
        self.client = client
        self.name_lookup = name_lookup
        self.thumb_width = thumb_width
        self.last_public_info: dict[str, Any] | None = None

    async def _sparql(self, query: str) -> list[dict[str, str | None]]:
        resp = await self.client.get(SPARQL_URL, params={"query": query, "format": "json"},
                                     headers={"Accept": "application/sparql-results+json"})
        resp.raise_for_status()
        return parse_bindings(resp.json())

    async def _imageinfo(self, file_name: str) -> dict[str, Any] | None:
        resp = await self.client.get(COMMONS_API, params={
            "action": "query", "format": "json", "prop": "imageinfo",
            "iiprop": "url|extmetadata", "iiurlwidth": str(self.thumb_width),
            "titles": f"File:{file_name}",
        })
        resp.raise_for_status()
        pages = resp.json().get("query", {}).get("pages", {})
        for page in pages.values():
            info = page.get("imageinfo")
            if info:
                return dict(info[0])
        return None

    async def lookup(self, vessel: VesselRef) -> PhotoCandidate | None:
        self.last_public_info = None
        rows: list[dict[str, str | None]] = []
        verified = False
        if vessel.imo:
            rows = await self._sparql(IMO_QUERY % int(vessel.imo))
            verified = True
        if not rows and self.name_lookup and vessel.name:
            safe = vessel.name.replace("\\", "").replace('"', "")
            candidates = await self._sparql(NAME_QUERY % safe)
            items = {r["item"] for r in candidates}
            conflicting = vessel.imo and any(r["imo"] and r["imo"] != str(vessel.imo) for r in candidates)
            if len(items) == 1 and not conflicting:
                rows = candidates
        items = {r["item"] for r in rows}
        if len(items) != 1:
            return None  # none, or ambiguous: never guess
        self.last_public_info = public_info_from(rows)
        image = next((r["image"] for r in rows if r["image"]), None)
        if not image:
            return None
        file_name = commons_file_name(image)
        info = await self._imageinfo(file_name)
        if not info:
            return None
        meta = info.get("extmetadata", {})
        license_name = strip_html(meta.get("LicenseShortName", {}).get("value"))
        artist = strip_html(meta.get("Artist", {}).get("value"))
        credit = strip_html(meta.get("Credit", {}).get("value"))
        attribution = " / ".join(x for x in (artist, credit) if x) or None
        return PhotoCandidate(
            url=info["url"], thumbnail_url=info.get("thumburl"), source="wikimedia_commons",
            license=license_name, attribution=attribution,
            provider_ref=info.get("descriptionurl") or f"File:{file_name}",
            source_page=info.get("descriptionurl"), verified=verified,
            public_info=self.last_public_info,
        )
