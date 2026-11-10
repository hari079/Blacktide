"""Back up what git does not hold: the database, the trained models and the reference data.

    python -m scripts.backup                       # into ./backups, keeps the newest 5
    python -m scripts.backup --dest D:/blacktide-backups --keep 10
    python -m scripts.backup --with-training-data  # also data/processed (re-downloadable, large)

Each run writes ``<dest>/<UTC timestamp>/`` with:

* ``ship.dump``: ``pg_dump -Fc`` of the live database, taken inside the postgres container,
  so it is consistent while ingestion keeps running. Restore with ``pg_restore``.
* ``artifacts.zip``: trained models and their metrics (``artifacts/``).
* ``reference.zip``: ports, anchorages and zones (``data/reference/``).
* ``manifest.json``: sizes and SHA-256 of every file, to check a copy is intact.

A backup on the same disk only protects against mistakes, not disk failure: point ``--dest``
at another drive or a synced cloud folder.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def dump_database(out: Path) -> None:
    """Stream pg_dump from the postgres container straight to a file."""
    tmp = out.with_suffix(".part")
    with tmp.open("wb") as fh:
        proc = subprocess.run(
            ["docker", "compose", "exec", "-T", "postgres", "sh", "-c",
             'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
            cwd=ROOT, stdout=fh, stderr=subprocess.PIPE,
        )
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"pg_dump failed: {proc.stderr.decode(errors='replace').strip()}")
    tmp.replace(out)


def zip_dir(src: Path, out: Path) -> None:
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for f in sorted(src.rglob("*")):
            if f.is_file() and "__pycache__" not in f.parts:
                zf.write(f, f.relative_to(src.parent))


def prune(dest: Path, keep: int) -> list[str]:
    runs = sorted(p for p in dest.iterdir() if p.is_dir() and (p / "manifest.json").exists())
    removed = []
    for old in runs[:-keep] if keep > 0 else []:
        shutil.rmtree(old)
        removed.append(old.name)
    return removed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", type=Path, default=ROOT / "backups")
    ap.add_argument("--keep", type=int, default=5, help="newest backups to keep in --dest (0 keeps all)")
    ap.add_argument("--with-training-data", action="store_true", help="also zip data/processed")
    a = ap.parse_args()

    run = a.dest / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    run.mkdir(parents=True)
    try:
        print("database ...", flush=True)
        dump_database(run / "ship.dump")
        for name, src, wanted in (("artifacts", ROOT / "artifacts", True),
                                  ("reference", ROOT / "data" / "reference", True),
                                  ("training-data", ROOT / "data" / "processed", a.with_training_data)):
            if wanted and src.exists():
                print(f"{name} ...", flush=True)
                zip_dir(src, run / f"{name}.zip")
    except BaseException:
        shutil.rmtree(run, ignore_errors=True)  # never leave a half backup that looks complete
        raise

    files = {f.name: {"bytes": f.stat().st_size, "sha256": sha256(f)} for f in sorted(run.iterdir())}
    (run / "manifest.json").write_text(json.dumps(
        {"created_utc": run.name, "files": files}, indent=2), encoding="utf-8")
    total = sum(v["bytes"] for v in files.values())
    print(f"backup written: {run} ({total / 1e6:.0f} MB)")
    for f, v in files.items():
        print(f"  {f}: {v['bytes'] / 1e6:.1f} MB")
    removed = prune(a.dest, a.keep)
    if removed:
        print(f"removed old backups: {', '.join(removed)}")


if __name__ == "__main__":
    sys.exit(main())
