"""Spark Structured Streaming job: rolling fleet metrics from Kafka ``ais.clean``.

For each region, over a 5-minute window sliding every minute, it computes active vessels, position
count and mean speed. Results are upserted into ``window_metric`` and published to ``ais.metrics``.
The watermark bounds Spark's state and tolerates reports arriving up to 2 minutes late.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import psycopg
from pyspark.sql import DataFrame, SparkSession
from pyspark.sql import functions as F
from pyspark.sql.types import (
    BooleanType,
    DoubleType,
    IntegerType,
    StringType,
    StructField,
    StructType,
)

from ship_analytics.kafka import TOPIC_CLEAN, TOPIC_METRICS, KafkaSettings, ensure_topics
from ship_analytics.logging import configure_logging, get_logger

logger = get_logger("stream_processor")

WINDOW = "5 minutes"
SLIDE = "1 minute"
WATERMARK = "2 minutes"
TRIGGER = "30 seconds"
METRICS = ("active_vessels", "positions", "mean_sog_knots")

CLEAN_SCHEMA = StructType([
    StructField("mmsi", IntegerType()),
    StructField("event_time", StringType()),
    StructField("lat", DoubleType()),
    StructField("lon", DoubleType()),
    StructField("sog", DoubleType()),
    StructField("suspect_jump", BooleanType()),
    StructField("region", StringType()),
    StructField("vessel_class", StringType()),
])

UPSERT = """
INSERT INTO window_metric (window_start, window_end, metric_name, dimensions_json, value)
VALUES (%s, %s, %s, %s::jsonb, %s)
ON CONFLICT (window_start, window_end, metric_name, dimensions_json)
DO UPDATE SET value = EXCLUDED.value
"""


def parse_events(raw: DataFrame) -> DataFrame:
    """Decode Kafka values and drop rows that cannot be windowed or are flagged as GPS jumps."""
    parsed = raw.select(F.from_json(F.col("value").cast("string"), CLEAN_SCHEMA).alias("e")).select("e.*")
    return (parsed
            .withColumn("event_time", F.to_timestamp("event_time"))
            .where(F.col("event_time").isNotNull() & F.col("mmsi").isNotNull())
            .where(~F.coalesce(F.col("suspect_jump"), F.lit(False))))


def aggregate(events: DataFrame) -> DataFrame:
    """Sliding-window metrics per region."""
    return (events
            .withWatermark("event_time", WATERMARK)
            .groupBy(F.window("event_time", WINDOW, SLIDE), F.coalesce(F.col("region"), F.lit("outside")).alias("region"))
            .agg(F.approx_count_distinct("mmsi").alias("active_vessels"),
                 F.count("*").alias("positions"),
                 F.avg("sog").alias("mean_sog_knots"))
            .select(F.col("window.start").alias("window_start"), F.col("window.end").alias("window_end"),
                    "region", *METRICS))


def metric_rows(rows: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
    """One ``window_metric`` row per metric. A window with no speed reports stores no mean speed."""
    out = []
    for row in rows:
        dims = json.dumps({"region": row["region"]})
        for name in METRICS:
            if row[name] is not None:
                out.append((row["window_start"], row["window_end"], name, dims, float(row[name])))
    return out


def sink_batch(batch: DataFrame, _batch_id: int, *, dsn: str, kafka_options: dict[str, str]) -> None:
    """Write one micro-batch. Upserts make a replay after a restart harmless."""
    batch = batch.persist()
    try:
        rows = [row.asDict() for row in batch.collect()]
        if rows:
            with psycopg.connect(dsn) as conn, conn.cursor() as cursor:
                cursor.executemany(UPSERT, metric_rows(rows))
            (batch.select(F.col("region").alias("key"), F.to_json(F.struct("*")).alias("value"))
             .write.format("kafka").options(**kafka_options).option("topic", TOPIC_METRICS).save())
        logger.info("windows written=%d", len(rows))
    finally:
        batch.unpersist()


def main() -> None:
    configure_logging(os.environ.get("SHIP_LOG_LEVEL", "INFO"), "json")
    kafka = KafkaSettings()
    ensure_topics(kafka)
    dsn = os.environ["SHIP_DATABASE_URL"]
    checkpoint = os.environ.get("SHIP_CHECKPOINT_DIR", "checkpoints")
    Path(checkpoint).mkdir(parents=True, exist_ok=True)
    options = kafka.spark_options()

    spark = SparkSession.builder.appName("aquatrace-window-metrics").getOrCreate()
    spark.sparkContext.setLogLevel("WARN")
    raw = (spark.readStream.format("kafka").options(**options)
           .option("subscribe", TOPIC_CLEAN)
           .option("startingOffsets", "latest")
           .option("failOnDataLoss", "false")
           .load())
    query = (aggregate(parse_events(raw)).writeStream
             .outputMode("update")
             .foreachBatch(lambda batch, batch_id: sink_batch(batch, batch_id, dsn=dsn, kafka_options=options))
             .option("checkpointLocation", checkpoint)
             .trigger(processingTime=TRIGGER)
             .start())
    logger.info("streaming %s -> window_metric and %s", TOPIC_CLEAN, TOPIC_METRICS)
    query.awaitTermination()


if __name__ == "__main__":
    main()
