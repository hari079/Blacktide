"""EventBus abstraction (``publish(topic, event)`` / ``subscribe(topic)``).

``InProcessEventBus`` fans out to bounded per-subscriber queues. A slow subscriber
never blocks the publisher: when its queue is full the subscription is marked
``overflowed`` (and its backlog dropped) so the consumer can resynchronise.

Swap for Redis Streams / Kafka later by implementing the same two methods.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Protocol

Event = dict[str, Any]


class Subscription:
    def __init__(self, bus: InProcessEventBus, topics: frozenset[str], maxsize: int) -> None:
        self._bus = bus
        self.topics = topics
        self.queue: asyncio.Queue[tuple[str, Event]] = asyncio.Queue(maxsize=maxsize)
        self.overflowed = False
        self.dropped = 0

    def offer(self, topic: str, event: Event) -> None:
        try:
            self.queue.put_nowait((topic, event))
        except asyncio.QueueFull:
            # Drop the backlog: the consumer must resync from a snapshot anyway.
            self.dropped += self.queue.qsize() + 1
            while not self.queue.empty():
                self.queue.get_nowait()
            self.overflowed = True

    async def get(self, timeout: float | None = None) -> tuple[str, Event] | None:
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except TimeoutError:
            return None

    def take_overflow(self) -> bool:
        flag, self.overflowed = self.overflowed, False
        return flag

    def close(self) -> None:
        self._bus._remove(self)

    async def __aiter__(self) -> AsyncIterator[tuple[str, Event]]:
        while True:
            yield await self.queue.get()


class EventBus(Protocol):
    async def publish(self, topic: str, event: Event) -> None: ...

    def subscribe(self, *topics: str, maxsize: int = 1000) -> Subscription: ...


class InProcessEventBus:
    def __init__(self) -> None:
        self._subs: list[Subscription] = []
        self.published: dict[str, int] = {}

    async def publish(self, topic: str, event: Event) -> None:
        self.published[topic] = self.published.get(topic, 0) + 1
        for sub in list(self._subs):
            if topic in sub.topics:
                sub.offer(topic, event)

    def subscribe(self, *topics: str, maxsize: int = 1000) -> Subscription:
        sub = Subscription(self, frozenset(topics), maxsize)
        self._subs.append(sub)
        return sub

    def _remove(self, sub: Subscription) -> None:
        if sub in self._subs:
            self._subs.remove(sub)

    @property
    def subscriber_count(self) -> int:
        return len(self._subs)


TOPIC_POSITIONS = "vessel.positions"
TOPIC_ANOMALY = "anomaly.created"
TOPIC_ZONE = "zone.event"
TOPIC_INGESTION = "ingestion.status"
ALL_TOPICS = (TOPIC_POSITIONS, TOPIC_ANOMALY, TOPIC_ZONE, TOPIC_INGESTION)

_bus: InProcessEventBus | None = None


def get_bus() -> InProcessEventBus:
    global _bus
    if _bus is None:
        _bus = InProcessEventBus()
    return _bus


def reset_bus() -> None:
    global _bus
    _bus = None
