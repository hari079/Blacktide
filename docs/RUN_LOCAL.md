# Running AquaTrace locally (Windows)

Prerequisites: Docker Desktop running, the Python venv in `.venv`, Node 18+,
and `SHIP_AISSTREAM_API_KEY` set in `.env` (server-side only).

Run each long-lived process in its own PowerShell window, from the repo root
`C:\Users\haris\Projects\AquaTrace`.

1. Database (TimescaleDB on 127.0.0.1:5433)

   ```powershell
   docker compose up -d postgres
   ```

2. Migrations (only needed after pulling new migrations)

   ```powershell
   .venv\Scripts\python.exe -m alembic upgrade head
   ```

3. Live ingestion from AISStream (runs until stopped)

   ```powershell
   .venv\Scripts\python.exe -m ingest
   ```

4. API on http://127.0.0.1:8000

   ```powershell
   .venv\Scripts\python.exe run_api.py
   ```

5. Analytics worker (detectors, baselines, risk scores)

   ```powershell
   .venv\Scripts\python.exe -m analytics.worker
   ```

6. Optional: photo enrichment

   ```powershell
   .venv\Scripts\python.exe -m enrich
   ```

7. Frontend on http://localhost:5173 (first time: `npm --prefix frontend install`)

   ```powershell
   npm --prefix frontend run dev
   ```

## Signing in

Local credentials live in `frontend/dev-login.local` (git-ignored). To create
another user or reset a password:

```powershell
$env:DEV_PW = "choose-a-password"
.venv\Scripts\python.exe -m services.api.v1.auth create-user <name> --role analyst --password-env DEV_PW
```

Roles: `viewer` < `analyst` < `admin`.

## Stopping

Ctrl+C in each window, then `docker compose stop postgres`. Data persists in
the `timescale-data` Docker volume.
