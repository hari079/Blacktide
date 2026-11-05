"""Export the API contract for the Bolt frontend.

    python -m scripts.export_contracts            # writes contracts/openapi.json + contracts/api-types.ts
    python -m scripts.export_contracts --check    # CI: fail if the committed files are stale

TypeScript types are generated with ``openapi-typescript`` (pinned) via npx.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "contracts"
OPENAPI_TS = "openapi-typescript@7.4.4"


def build_spec() -> dict[str, object]:
    os.environ.setdefault("AUTH_MODE", "disabled")
    os.environ.setdefault("ENVIRONMENT", "local")
    from services.api.v1.app import create_app

    spec = create_app().openapi()
    spec["info"]["description"] = (
        "AquaTrace public API. All JSON responses carry `meta` with provenance "
        "(`source`, `generated_at`, `data_age_seconds`, `method`, `window`, `notes`). "
        "Auth: `Authorization: Bearer <access token>` from `POST /api/v1/auth/token`. "
        "bbox query parameters are `min_lat,min_lon,max_lat,max_lon`; GeoJSON coordinates are `[lon, lat]`."
    )
    spec["components"].setdefault("securitySchemes", {})["bearer"] = {"type": "http", "scheme": "bearer",
                                                                      "bearerFormat": "JWT"}
    spec["security"] = [{"bearer": []}]
    return spec


def build_stream_spec() -> dict[str, object]:
    """WebSocket protocol models as an OpenAPI components document (for TS generation)."""
    from pydantic import BaseModel
    from pydantic.json_schema import models_json_schema

    from services.realtime import protocol as p

    models: list[type[BaseModel]] = [p.SubscribeMsg, p.AuthMsg, p.SimpleClientMsg, p.HelloMsg, p.SnapshotMsg, p.DeltaMsg,
              p.AnomalyCreatedMsg, p.ZoneEventMsg, p.IngestionStatusMsg, p.PingMsg, p.ErrorMsg]
    _, schema = models_json_schema([(m, "serialization") for m in models],
                                   ref_template="#/components/schemas/{model}")
    schemas = schema.get("$defs", {})
    schemas["ClientMessage"] = {"oneOf": [{"$ref": f"#/components/schemas/{m}"}
                                          for m in ("SubscribeMsg", "AuthMsg", "SimpleClientMsg")]}
    schemas["ServerMessage"] = {"oneOf": [{"$ref": f"#/components/schemas/{m.__name__}"} for m in models[3:]]}
    return {"openapi": "3.1.0", "info": {"title": "AquaTrace stream protocol", "version": p.PROTOCOL,
                                         "description": (p.__doc__ or "").strip()},
            "paths": {}, "components": {"schemas": schemas}}


def generate_ts(spec_path: Path, ts_path: Path) -> None:
    npx = shutil.which("npx") or shutil.which("npx.cmd")
    if not npx:
        raise SystemExit("npx not found: install Node.js 18+ to generate TypeScript types")
    subprocess.run([npx, "--yes", OPENAPI_TS, str(spec_path), "-o", str(ts_path)], check=True,
                   cwd=ROOT, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    outputs = {
        "openapi.json": json.dumps(build_spec(), indent=2, sort_keys=True) + "\n",
        "stream-protocol.json": json.dumps(build_stream_spec(), indent=2, sort_keys=True) + "\n",
    }
    if args.check:
        stale = [n for n, text in outputs.items()
                 if not (OUT / n).exists() or (OUT / n).read_text(encoding="utf-8") != text]
        if stale:
            print(f"stale contracts {stale}; run: python -m scripts.export_contracts", file=sys.stderr)
            raise SystemExit(1)
        print("contracts up to date")
        return
    OUT.mkdir(exist_ok=True)
    for name, text in outputs.items():
        (OUT / name).write_text(text, encoding="utf-8")
    for spec_name, ts_name in (("openapi.json", "api-types.ts"), ("stream-protocol.json", "stream-types.ts")):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_ts = Path(tmp) / ts_name
            generate_ts(OUT / spec_name, tmp_ts)
            header = f"// Generated from contracts/{spec_name} by scripts/export_contracts.py. Do not edit.\n"
            (OUT / ts_name).write_text(header + tmp_ts.read_text(encoding="utf-8"), encoding="utf-8")
    print("wrote contracts/{openapi.json,api-types.ts,stream-protocol.json,stream-types.ts}")


if __name__ == "__main__":
    main()
