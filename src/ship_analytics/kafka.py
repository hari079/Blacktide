"""Kafka settings and topics shared by every service.

Data flow (see docs/ARCHITECTURE.md)::

    AISStream -> producer -> ais.raw -> writer -> TimescaleDB
                                          |-> ais.clean  -> API WebSocket feed, Spark
                                          |-> ais.invalid
                                          |-> ais.dlq
    Spark -> ais.metrics
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from confluent_kafka.admin import AdminClient, ConfigResource, NewTopic
from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

TOPIC_RAW = "ais.raw"
TOPIC_CLEAN = "ais.clean"
TOPIC_INVALID = "ais.invalid"
TOPIC_DLQ = "ais.dlq"
TOPIC_METRICS = "ais.metrics"

HEADER_RECEIVED_AT = "received_at"

_DAY_MS = 24 * 3600 * 1000
_GIB = 1024**3


@dataclass(frozen=True, slots=True)
class TopicSpec:
    name: str
    partitions: int
    retention_ms: int
    retention_bytes: int  # per partition

    @property
    def config(self) -> dict[str, str]:
        return {"retention.ms": str(self.retention_ms), "retention.bytes": str(self.retention_bytes)}


# ais.raw keeps untouched frames, so the pipeline can be replayed after a bug fix or a rule change.
TOPICS = (
    TopicSpec(TOPIC_RAW, 6, 3 * _DAY_MS, 2 * _GIB),
    TopicSpec(TOPIC_CLEAN, 6, 1 * _DAY_MS, 1 * _GIB),
    TopicSpec(TOPIC_INVALID, 3, 7 * _DAY_MS, 256 * 1024**2),
    TopicSpec(TOPIC_DLQ, 3, 14 * _DAY_MS, 256 * 1024**2),
    TopicSpec(TOPIC_METRICS, 3, 7 * _DAY_MS, 256 * 1024**2),
)


class KafkaSettings(BaseSettings):
    """``SHIP_KAFKA_*`` settings. Production must use SSL or SASL_SSL."""

    model_config = SettingsConfigDict(env_file=".env", env_prefix="SHIP_KAFKA_", extra="ignore")

    brokers: str = "localhost:29092"
    security_protocol: str = "PLAINTEXT"
    sasl_mechanism: str | None = None
    sasl_username: str | None = None
    sasl_password: SecretStr | None = None
    ssl_ca_location: str | None = None
    replication_factor: int = 1

    def client_config(self, client_id: str) -> dict[str, Any]:
        """librdkafka settings for a producer, consumer or admin client."""
        config: dict[str, Any] = {
            "bootstrap.servers": self.brokers,
            "client.id": client_id,
            "security.protocol": self.security_protocol,
        }
        if self.security_protocol in {"SASL_PLAINTEXT", "SASL_SSL"}:
            if not (self.sasl_mechanism and self.sasl_username and self.sasl_password):
                raise ValueError("Kafka SASL needs mechanism, username and password")
            config.update({
                "sasl.mechanism": self.sasl_mechanism,
                "sasl.username": self.sasl_username,
                "sasl.password": self.sasl_password.get_secret_value(),
            })
        if self.security_protocol in {"SSL", "SASL_SSL"} and self.ssl_ca_location:
            config["ssl.ca.location"] = self.ssl_ca_location
        return config

    def producer_config(self, client_id: str) -> dict[str, Any]:
        """Durable, ordered, low-latency producer settings."""
        return {
            **self.client_config(client_id),
            "enable.idempotence": True,  # retries cannot duplicate or reorder within a partition
            "acks": "all",
            "linger.ms": 5,
            "compression.type": "lz4",
            "queue.buffering.max.messages": 200_000,
        }

    def consumer_config(self, client_id: str, group_id: str, *, offset_reset: str = "earliest") -> dict[str, Any]:
        """Manually committed consumer settings tuned for low fetch latency."""
        return {
            **self.client_config(client_id),
            "group.id": group_id,
            "enable.auto.commit": False,
            "auto.offset.reset": offset_reset,
            "fetch.wait.max.ms": 20,
            "fetch.min.bytes": 1,
        }

    def spark_options(self) -> dict[str, str]:
        """Options for Spark's JVM Kafka connector."""
        options = {"kafka.bootstrap.servers": self.brokers, "kafka.security.protocol": self.security_protocol}
        if self.security_protocol in {"SASL_PLAINTEXT", "SASL_SSL"}:
            if not (self.sasl_mechanism and self.sasl_username and self.sasl_password):
                raise ValueError("Kafka SASL needs mechanism, username and password")
            password = self.sasl_password.get_secret_value()
            options["kafka.sasl.mechanism"] = self.sasl_mechanism
            options["kafka.sasl.jaas.config"] = (
                "org.apache.kafka.common.security.plain.PlainLoginModule required "
                f'username="{self.sasl_username}" password="{password}";'
            )
        return options


@lru_cache
def get_kafka_settings() -> KafkaSettings:
    return KafkaSettings()


def ensure_topics(settings: KafkaSettings | None = None, *, timeout_s: float = 30.0) -> None:
    """Create missing topics and apply retention. Safe to call from every service."""
    settings = settings or get_kafka_settings()
    client = AdminClient(settings.client_config("topic-admin"))
    futures = client.create_topics(
        [NewTopic(t.name, num_partitions=t.partitions, replication_factor=settings.replication_factor,
                  config=t.config) for t in TOPICS],
        request_timeout=timeout_s,
    )
    for name, future in futures.items():
        try:
            future.result(timeout_s)
        except Exception as exc:
            if "TOPIC_ALREADY_EXISTS" not in str(exc):
                raise RuntimeError(f"could not create topic {name}") from exc
    resources = [ConfigResource(ConfigResource.Type.TOPIC, t.name, set_config=t.config) for t in TOPICS]
    for resource, future in client.alter_configs(resources).items():
        try:
            future.result(timeout_s)
        except Exception as exc:
            raise RuntimeError(f"could not configure topic {resource.name}") from exc
