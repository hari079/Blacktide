# Application image: producer, writer, analytics worker, enrichment, API and migrations.
FROM python:3.12-slim AS builder

ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DEFAULT_TIMEOUT=300 \
    PIP_RETRIES=5

# hnswlib compiles from source. The compiler stays in this stage, not in the runtime image.
RUN apt-get update && apt-get install -y --no-install-recommends g++ \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv "$VIRTUAL_ENV"

# CPU-only PyTorch first: the default wheel bundles several GB of CUDA libraries.
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu "torch>=2.6,<3"

# Dependency layer, stable across source changes.
WORKDIR /app
COPY pyproject.toml ./
RUN touch README.md && mkdir -p src/ship_analytics && touch src/ship_analytics/__init__.py     && pip install --no-cache-dir .
COPY src ./src
RUN pip install --no-cache-dir --no-deps --force-reinstall .

FROM python:3.12-slim AS runtime

ENV VIRTUAL_ENV=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SHIP_LOG_FORMAT=json

# OpenMP runtime for scikit-learn and PyTorch.
RUN apt-get update && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --from=builder /opt/venv /opt/venv
COPY services ./services
COPY ingest ./ingest
COPY analytics ./analytics
COPY enrich ./enrich
COPY models ./models
COPY investigation ./investigation
COPY assets ./assets
COPY config ./config
COPY db/alembic ./db/alembic
COPY alembic.ini ./

# Volume mount points must exist and be owned by appuser, or Docker creates them owned by root.
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data/photo_cache /app/data/photos \
    && chown -R appuser:appuser /app
USER appuser
