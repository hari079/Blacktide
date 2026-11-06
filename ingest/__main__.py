"""``python -m ingest producer`` (AISStream -> Kafka) or ``python -m ingest writer`` (Kafka -> DB)."""

from ingest.aisstream_client import main

main()
