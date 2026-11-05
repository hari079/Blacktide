import argparse
import logging
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from confluent_kafka import Producer

from ship_analytics.config import get_settings
from ship_analytics.kafka import ensure_topics
from ship_analytics.schemas import AisEvent

logger = logging.getLogger("producer.replay")


def events_from_jsonl(path: Path, shift_to_now: bool = False) -> Iterator[AisEvent]:
    parsed: list[AisEvent] = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            parsed.append(AisEvent.model_validate_json(line))
        except Exception as exc:
            raise ValueError(f"invalid event at {path}:{line_number}") from exc
    if not shift_to_now or not parsed:
        yield from parsed
        return
    latest = max(event.event_time for event in parsed)
    run_id = uuid4().hex
    anchor = datetime.now(UTC)
    for event in parsed:
        shifted_time = anchor + (event.event_time - latest)
        yield event.model_copy(
            update={
                "event_id": f"demo:{run_id}:{event.event_id}",
                "event_time": shifted_time,
                "ingested_at": shifted_time,
            }
        )


def publish(path: Path, rate_per_second: float, loop: bool, shift_to_now: bool = False, force: bool = False) -> None:
    settings = get_settings()
    if settings.data_mode != "simulated" and not force:
        raise RuntimeError(
            f"Replay rejected: DATA_MODE is '{settings.data_mode}'. "
            "To run simulated replay, set SHIP_DATA_MODE=simulated in your environment or use --allow-simulated."
        )
    ensure_topics(settings.kafka_brokers)
    producer_config = {
        "bootstrap.servers": settings.kafka_brokers,
        "client.id": "ais-replay",
        "security.protocol": settings.kafka_security_protocol,
    }
    if settings.kafka_security_protocol in {"SASL_PLAINTEXT", "SASL_SSL"}:
        producer_config.update(
            {
                "sasl.mechanism": settings.kafka_sasl_mechanism,
                "sasl.username": settings.kafka_sasl_username,
                "sasl.password": settings.kafka_sasl_password,
            }
        )
    if settings.kafka_security_protocol in {"SSL", "SASL_SSL"}:
        producer_config["ssl.ca.location"] = settings.kafka_ssl_ca_location
    producer = Producer(producer_config)
    delay = 1 / rate_per_second

    while True:
        count = 0
        for event in events_from_jsonl(path, shift_to_now):
            simulated_event = event.model_copy(update={"source": "simulated"})
            producer.produce(
                "ais.raw",
                key=str(simulated_event.mmsi),
                value=simulated_event.model_dump_json(),
            )
            producer.poll(0)
            count += 1
            time.sleep(delay)
        producer.flush(10)
        logger.info("published %d event(s) from %s", count, path)
        if not loop:
            return


def main() -> None:
    parser = argparse.ArgumentParser(description="Replay canonical AIS JSONL events to Kafka.")
    parser.add_argument("--file", type=Path, required=True)
    parser.add_argument("--rate", type=float, default=5.0, help="events per second")
    parser.add_argument("--loop", action="store_true")
    parser.add_argument("--shift-to-now", action="store_true", help="shift historical sample timestamps into the current live window")
    parser.add_argument("--allow-simulated", action="store_true", help="allow simulated replay even if SHIP_DATA_MODE is not simulated")
    args = parser.parse_args()
    if args.rate <= 0:
        parser.error("--rate must be greater than zero")
    publish(args.file, args.rate, args.loop, args.shift_to_now, force=args.allow_simulated)


if __name__ == "__main__":
    main()
