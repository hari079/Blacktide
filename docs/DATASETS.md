# Training datasets

The trajectory models currently train on three days of Danish data, one day each for training, calibration and testing. More days and more regions are the biggest remaining improvement.

## What to download, in priority order

| Priority | Dataset | Why | Size guide | Format | Access |
|---|---|---|---|---|---|
| **1** | **Danish Maritime Authority (DMA)**, 60–90 days | Already supported. Same region and pipeline as the current models. Busy traffic with ferries, cargo and fishing. | About 600 MB per day as a zip; about 50 MB per day after `fetch_dma` | Daily CSV in zip | Free: [aisdata.ais.dk](http://aisdata.ais.dk/) |
| **2** | **NOAA MarineCadastre**, 30–60 days | A second region to test whether models generalise. Good vessel-type labels. One-minute data for all US coastal waters. | Check the listing; daily files are large | CSV or `.zst`, depending on year | Free: [hub.marinecadastre.gov](https://hub.marinecadastre.gov) |
| **3** | **Norwegian Coastal Administration (Kystverket)** | Long, open coastal passages and Arctic routes, unlike the other two. | Depends on the area you order | CSV or (Geo)Parquet | [Public download](https://ais-public.kystverket.no) or [HAIS](https://hais.kystverket.no). Check the licence first. |
| **4** | **Your own live data** | The only source with AISStream's real reporting gaps in many regions. | Grows automatically | TimescaleDB | Already collecting |

## Recommended first download

Start with DMA, because it needs no new code. The script handles one day at a time: it downloads the day's zip (580–740 MB), converts it to Parquet (about 50 MB), deletes the zip, then moves on. So 90 days keep about 4.5 GB on disk and never need more than about 0.75 GB of temporary space.

Run it from the project folder. Dates can be single days or inclusive `START:END` ranges:

```bash
uv run python -m scripts.fetch_dma 2026-08-10:2026-11-07
```

The run is safe to repeat. Days that already have a Parquet file are skipped. A dropped connection resumes from the partial download and retries with backoff. A day that still fails is listed at the end, so running the same command again fetches only what is missing. DMA publishes each day with a delay of a few days.

Then train with whole-day splits, keeping time order so the test days are never seen in training:

```bash
uv run python -m models.train --train 2026-08-10:2026-10-20 --calib 2026-10-21:2026-10-26 --test 2026-10-27:2026-11-07 --only trajectory --no-promote
```

`--no-promote` lets you compare a run before it replaces the served model; drop it once you are happy with the results.

## Before training on NOAA or Kystverket

Their columns differ from DMA's, so each needs a small loader in `scripts/`, like `fetch_dma.py`, that writes the same Parquet columns: `t, mmsi, lat, lon, sog, cog, nav, vessel_class, length`.

NOAA's download format changed in recent years, with newer files using Zstandard compression and changed field names. Check the [data dictionary](https://coast.noaa.gov/data/marinecadastre/ais/data-dictionary.pdf) for your year.

## How much is enough

| Data | Expected result |
|---|---|
| 3 days (now) | Works, but only one day of real test conditions |
| 30 days | Stable results, covering weekly patterns |
| 90 days plus a second region | A credible production model, with generalisation measured |

Results improve most for vessels that turn, such as ferries. Straight-running ships are already close to the dead-reckoning limit.

## Labelled anomalies

No large open dataset of labelled AIS anomalies exists that this project can use directly, so the anomaly evaluation uses injected scenarios. The confirm and dismiss buttons on the Anomalies page are the best route to real labels: each analyst decision is a label for later training.

## Sources

- [NOAA Marine Cadastre](https://marinecadastre.gov/ais)
- [NOAA Nationwide AIS 2025 record](https://www.fisheries.noaa.gov/inport/item/77594)
- [Kystverket Historic AIS record](https://geonorge.no:/geonetworktest/srv/api/records/6a58c9e5-302c-454b-b229-2a317b1ac902)
- [Kystverket public AIS download record](https://www.geonorge.no/geonetworktest/srv/api/records/7997fd76-83f9-4e94-bfe7-f4677a6cd787)
