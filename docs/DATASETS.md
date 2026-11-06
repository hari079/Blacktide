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

Start with DMA, because it needs no new code. This fetches 30 days, using about 1.5 GB of final storage and about 20 GB of temporary zip space, one day at a time:

```bash
python -m scripts.fetch_dma 2026-10-01 2026-10-02 2026-10-03
```

List every date you want after the command. Pick continuous dates and include weekdays and weekends, so the model sees both patterns.

Then train with whole-day splits, keeping time order so the test days are never seen in training:

```bash
python -m models.train --train 2026-10-01:2026-10-21 --calib 2026-10-22:2026-10-24 --test 2026-10-25:2026-10-30 --only trajectory
```

Use `--no-promote` to compare a run before it replaces the served model.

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
