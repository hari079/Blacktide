"""Photo resolution and the Wikimedia provider (HTTP mocked)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from enrich.photos import (
    SILHOUETTE_DIR,
    SILHOUETTES,
    VesselRef,
    local_photo,
    resolve_photo,
    silhouette_class,
)
from enrich.wikimedia import WikimediaProvider, commons_file_name, strip_html


def test_every_silhouette_exists() -> None:
    for name in SILHOUETTES:
        assert (SILHOUETTE_DIR / f"{name}.svg").is_file()


@pytest.mark.parametrize(("cls", "code", "expected"), [
    ("military", 35, "naval"), ("pleasure", 36, "sailing"), ("pleasure", 37, "pleasure"),
    ("tanker", 80, "tanker"), (None, None, "unknown"), ("other", 33, "unknown"),
])
def test_silhouette_mapping(cls: str | None, code: int | None, expected: str) -> None:
    assert silhouette_class(cls, code) == expected


def test_photo_priority(tmp_path: Path) -> None:
    row: dict[str, Any] = {"mmsi": 232000001, "imo": 9074729, "vessel_class": "cargo", "ship_type_code": 70}
    placeholder = resolve_photo(row, tmp_path, "http://api")
    assert placeholder.is_placeholder and placeholder.url == "http://api/api/v1/assets/silhouettes/cargo.svg"

    row.update(photo_url="https://upload.wikimedia.org/x.jpg", photo_source="wikimedia_commons",
               photo_license="CC BY-SA 4.0", photo_attribution="Someone", photo_verified=True)
    commons = resolve_photo(row, tmp_path)
    assert not commons.is_placeholder and commons.license == "CC BY-SA 4.0"

    (tmp_path / "9074729.jpg").write_bytes(b"\xff\xd8")
    (tmp_path / "9074729.json").write_text(json.dumps({"license": "licensed", "attribution": "Owner"}))
    operator = resolve_photo(row, tmp_path)
    assert operator.source == "operator" and operator.attribution == "Owner"


def test_local_photo_by_mmsi(tmp_path: Path) -> None:
    (tmp_path / "232000001.png").write_bytes(b"x")
    p = local_photo(tmp_path, 232000001, None)
    assert p and p.url.endswith("/232000001.png") and p.license == "operator-supplied"


def test_helpers() -> None:
    assert commons_file_name("http://commons.wikimedia.org/wiki/Special:FilePath/En%20Avant_9.jpg") == "En Avant 9.jpg"
    assert strip_html('<a href="x">kees &amp; torn</a>') == "kees & torn"
    assert strip_html(None) is None


def _mock(sparql: dict[str, Any], imageinfo: dict[str, Any] | None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "query.wikidata.org":
            return httpx.Response(200, json=sparql)
        return httpx.Response(200, json={"query": {"pages": {"1": {"imageinfo": [imageinfo]} if imageinfo else {}}}})
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _binding(item: str, image: str | None = None, label: str = "EN AVANT 9") -> dict[str, Any]:
    b: dict[str, Any] = {"item": {"value": f"http://www.wikidata.org/entity/{item}"}, "itemLabel": {"value": label}}
    if image:
        b["image"] = {"value": f"http://commons.wikimedia.org/wiki/Special:FilePath/{image}"}
    return b


@pytest.mark.asyncio
async def test_wikimedia_imo_match_with_license() -> None:
    info = {"url": "https://upload.wikimedia.org/a.jpg", "thumburl": "https://upload.wikimedia.org/t.jpg",
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:A.jpg",
            "extmetadata": {"LicenseShortName": {"value": "CC BY-SA 2.0"}, "Artist": {"value": "<b>kees</b>"}}}
    async with _mock({"results": {"bindings": [_binding("Q1", "A.jpg")]}}, info) as client:
        p = WikimediaProvider(client)
        c = await p.lookup(VesselRef(244850515, 9163910, "EN AVANT 9", "tug", 52))
    assert c and c.verified and c.license == "CC BY-SA 2.0" and c.attribution == "kees"
    assert c.public_info and c.public_info["wikidata_id"] == "Q1"


@pytest.mark.asyncio
async def test_wikimedia_ambiguous_imo_is_rejected() -> None:
    sparql = {"results": {"bindings": [_binding("Q1", "A.jpg"), _binding("Q2", "B.jpg")]}}
    async with _mock(sparql, None) as client:
        assert await WikimediaProvider(client).lookup(VesselRef(1, 9163910, "X", None, None)) is None


@pytest.mark.asyncio
async def test_wikimedia_no_imo_and_name_lookup_off() -> None:
    async with _mock({"results": {"bindings": [_binding("Q1", "A.jpg")]}}, None) as client:
        assert await WikimediaProvider(client).lookup(VesselRef(1, None, "X", None, None)) is None


@pytest.mark.asyncio
async def test_qid_label_dropped() -> None:
    async with _mock({"results": {"bindings": [_binding("Q9", None, label="Q9")]}}, None) as client:
        p = WikimediaProvider(client)
        assert await p.lookup(VesselRef(1, 9163910, "X", None, None)) is None
    assert p.last_public_info == {"wikidata_id": "Q9", "source": "wikidata", "license": "CC0-1.0"}
