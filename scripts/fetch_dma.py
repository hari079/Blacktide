"""Download Danish Maritime Authority AIS days and reduce them to Parquet for model training.

    python -m scripts.fetch_dma 2026-10-30 2026-10-31 2026-11-01

Source: http://aisdata.ais.dk (DMA open data). Each daily zip (~600 MB) is streamed to
``data/raw/dma/``; the CSV inside is read in chunks straight from the zip (never fully
extracted), filtered and thinned, written to ``data/processed/dma/<day>.parquet`` and the
zip is then deleted.

Filtering: Class A vessels, 9-digit ship MMSIs, valid positions (no 91/181, no 0/0),
SOG < 102.3, and at most one fix per vessel per ``--thin-s`` seconds (default 30 s,
comparable to what a dense terrestrial network delivers and ~10x smaller).
"""

from __future__ import annotations

import argparse
import io
import zipfile
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

BASE = "http://aisdata.ais.dk.s3.eu-central-1.amazonaws.com"
ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw" / "dma"
OUT = ROOT / "data" / "processed" / "dma"

COLS = {"# Timestamp": "t", "Type of mobile": "mobile", "MMSI": "mmsi", "Latitude": "lat", "Longitude": "lon",
        "Navigational status": "nav", "ROT": "rot", "SOG": "sog", "COG": "cog", "Heading": "heading",
        "IMO": "imo", "Name": "name", "Ship type": "ship_type", "Length": "length", "Width": "width",
        "Destination": "destination"}
NAV = {"Under way using engine": 0, "At anchor": 1, "Not under command": 2, "Restricted maneuverability": 3,
       "Constrained by her draught": 4, "Moored": 5, "Aground": 6, "Engaged in fishing": 7,
       "Under way sailing": 8, "Reserved for future amendment [HSC]": 9, "Reserved for future amendment [WIG]": 10,
       "Power-driven vessel towing astern": 11, "Power-driven vessel pushing ahead or towing alongside": 12,
       "Reserved for future use": 13, "AIS-SART is active": 14, "Unknown value": 15}
# DMA ship type text -> AquaTrace vessel class
CLASS = {"Cargo": "cargo", "Tanker": "tanker", "Passenger": "passenger", "Fishing": "fishing", "Tug": "tug",
         "Towing": "tug", "Towing long/wide": "tug", "Military": "military", "Law enforcement": "military",
         "Pleasure": "pleasure", "Sailing": "pleasure", "SAR": "sar", "HSC": "passenger", "Pilot": "other",
         "Dredging": "other", "Diving": "other", "Port tender": "other", "Anti-pollution": "other",
         "Medical": "other", "WIG": "other", "Other": "other", "Not party to conflict": "other",
         "Spare 1": "other", "Spare 2": "other", "Reserved": "other"}


def download(day: str) -> Path:
    RAW.mkdir(parents=True, exist_ok=True)
    path = RAW / f"aisdk-{day}.zip"
    if path.exists():
        return path
    tmp = path.with_suffix(".part")
    with httpx.stream("GET", f"{BASE}/aisdk-{day}.zip", timeout=120, follow_redirects=True) as r:
        r.raise_for_status()
        with tmp.open("wb") as fh:
            for chunk in r.iter_bytes(1 << 20):
                fh.write(chunk)
    tmp.rename(path)
    return path


def reduce_chunk(df: pd.DataFrame) -> pd.DataFrame:
    df = df.rename(columns=COLS)[list(COLS.values())]
    df = df[df["mobile"] == "Class A"]
    df = df[(df["mmsi"] >= 200_000_000) & (df["mmsi"] <= 799_999_999)]
    for c in ("lat", "lon", "sog", "cog", "heading", "rot", "length", "width"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df[df["lat"].between(-90, 90) & df["lon"].between(-180, 180) & ~((df["lat"] == 0) & (df["lon"] == 0))]
    df.loc[df["sog"] >= 102.2, "sog"] = np.nan
    df.loc[df["cog"] >= 360, "cog"] = np.nan
    df.loc[(df["heading"] > 359) | (df["heading"] < 0), "heading"] = np.nan
    df["t"] = pd.to_datetime(df["t"], format="%d/%m/%Y %H:%M:%S", utc=True, errors="coerce")
    df = df.dropna(subset=["t"])
    df["nav"] = df["nav"].map(NAV).astype("float32")
    df["vessel_class"] = df["ship_type"].map(CLASS)
    return df.drop(columns=["mobile", "ship_type"])


def convert(zip_path: Path, day: str, thin_s: int) -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    out = OUT / f"{day}.parquet"
    parts = []
    with zipfile.ZipFile(zip_path) as zf:
        name = next(n for n in zf.namelist() if n.endswith(".csv"))
        with zf.open(name) as raw:
            reader = pd.read_csv(io.TextIOWrapper(raw, encoding="utf-8", errors="replace"), chunksize=1_000_000,
                                 usecols=list(COLS), dtype={"MMSI": "int64", "IMO": "string", "Name": "string",
                                                            "Destination": "string", "Navigational status": "string",
                                                            "Ship type": "string", "Type of mobile": "string"},
                                 low_memory=False)
            for chunk in reader:
                part = reduce_chunk(chunk)
                part["bucket"] = part["t"].astype("int64") // (thin_s * 1_000_000_000)
                parts.append(part.drop_duplicates(["mmsi", "bucket"]))
    df = pd.concat(parts, ignore_index=True).sort_values(["mmsi", "t"])
    # Thin to one fix per vessel per thin_s seconds (first fix in each bucket; chunks may split a bucket).
    df = df.drop_duplicates(["mmsi", "bucket"]).drop(columns=["bucket"])
    # Static fields: carry the most common non-null value per vessel (DMA repeats them per row).
    for c in ("vessel_class", "length", "name", "imo", "destination"):
        mode = df.dropna(subset=[c]).groupby("mmsi")[c].agg(lambda s: s.value_counts().index[0])
        df[c] = df["mmsi"].map(mode)
    df.to_parquet(out, index=False)
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("days", nargs="+", help="YYYY-MM-DD")
    ap.add_argument("--thin-s", type=int, default=30)
    ap.add_argument("--keep-zip", action="store_true")
    a = ap.parse_args()
    for day in a.days:
        z = download(day)
        out = convert(z, day, a.thin_s)
        rows = len(pd.read_parquet(out, columns=["mmsi"]))
        print(f"{day}: {rows:,} fixes -> {out.relative_to(ROOT)} ({out.stat().st_size / 1e6:.0f} MB)")
        if not a.keep_zip:
            z.unlink()


if __name__ == "__main__":
    main()
