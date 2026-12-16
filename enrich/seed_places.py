"""Load named places (towns and cities) into ``places`` from GeoNames, for "near <place>" questions.

Data: GeoNames ``cities1000`` (every place with 1,000+ people, with its alternate names),
``countryInfo.txt`` and ``admin1CodesASCII.txt`` from https://download.geonames.org/export/dump/
(CC BY 4.0, GeoNames).
Download them into one folder, unzip ``cities1000.zip``, then:

    python -m enrich.seed_places --dir data/reference/geonames

The table is replaced on every run.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
from pathlib import Path

import psycopg

csv.field_size_limit(sys.maxsize if sys.maxsize < 2**31 else 2**31 - 1)


def read_countries(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line and not line.startswith("#"):
            f = line.split("\t")
            out[f[0]] = f[4]
    return out


def read_admin1(path: Path) -> dict[str, str]:
    out = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        f = line.split("\t")
        if len(f) >= 3:
            out[f[0]] = f[2]
    return out


def rows(folder: Path):
    countries = read_countries(folder / "countryInfo.txt")
    admin1 = read_admin1(folder / "admin1CodesASCII.txt")
    with (folder / "cities1000.txt").open(encoding="utf-8", newline="") as fh:
        for f in csv.reader(fh, delimiter="\t", quoting=csv.QUOTE_NONE):
            if len(f) < 15 or not f[8]:
                continue
            own = {f[1].lower(), (f[2] or f[1]).lower()}
            alt = sorted({a.strip().lower() for a in f[3].split(",") if len(a.strip()) >= 3} - own)
            yield (int(f[0]), f[1], f[2] or f[1], f[8], countries.get(f[8]), admin1.get(f"{f[8]}.{f[10]}"),
                   int(f[14] or 0), float(f[4]), float(f[5])), alt


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--dir", type=Path, default=Path("data/reference/geonames"))
    p.add_argument("--database-url", default=os.environ.get("DATABASE_URL") or os.environ.get("SHIP_DATABASE_URL"))
    a = p.parse_args(argv)
    if not a.database_url:
        p.error("set DATABASE_URL or pass --database-url")
    with psycopg.connect(a.database_url) as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE places CASCADE")
        alts: list[tuple[int, str]] = []
        with cur.copy("COPY places (id, name, ascii, country, country_name, admin1, population, lat, lon, geom) "
                      "FROM STDIN") as cp:
            n = 0
            for r, alt in rows(a.dir):
                cp.write_row((*r, f"SRID=4326;POINT({r[8]} {r[7]})"))
                alts += [(r[0], x) for x in alt]
                n += 1
        with cur.copy("COPY place_names (place_id, name) FROM STDIN") as cp:
            for x in alts:
                cp.write_row(x)
        conn.commit()
    print(f"loaded {n} places and {len(alts)} alternate names")


if __name__ == "__main__":
    main()
