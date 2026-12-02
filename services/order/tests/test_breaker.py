"""Unit-тесты circuit breaker и Kafka-продюсера (задача 4.2).

Проверяются: размыкание после порога подряд идущих ошибок публикаций,
half-open восстановление и поведение публикации с заглушкой продюсера
(ключ = event_id, топик задаётся вызовом).
"""

from __future__ import annotations

import uuid

import pytest
from common.events import EventEnvelope

from app import kafka
from app.config import settings
from app.services.breaker import (
    BreakerOpenError,
    CircuitBreaker,
    relay_breaker,
)


class _StubProducer:
    """Заглушка aiokafka-продюсера: записывает вызовы."""

    def __init__(self, *, fail: bool = False):
        self.sent: list[tuple[str, dict, str | None]] = []
        self.fail = fail
        self.started = False
        self.stopped = False

    async def start(self) -> None:
        self.started = True

    async def stop(self) -> None:
        self.stopped = True

    async def send_and_wait(
        self, topic: str, value: dict, key: str | None = None
    ) -> None:
        if self.fail:
            raise RuntimeError("kafka down")
        self.sent.append((topic, value, key))


def _envelope() -> EventEnvelope:
    return EventEnvelope(
        event_id=uuid.uuid4(),
        event_type="order.test",
        producer="order-service",
        correlation_id=uuid.uuid4(),
        payload={"x": 1},
    )


async def test_publish_envelope_uses_row_topic_and_event_key() -> None:
    producer = _StubProducer()
    envelope = _envelope()
    await kafka.publish_envelope(producer, envelope, topic="some.topic")
    topic, value, key = producer.sent[0]
    assert topic == "some.topic"
    assert key == str(envelope.event_id)
    assert value["event_id"] == str(envelope.event_id)


async def test_relay_breaker_opens_after_threshold() -> None:
    """Подряд идущие ошибки публикации размыкают relay_breaker."""
    breaker = CircuitBreaker(
        failure_threshold=settings.breaker_failure_threshold,
        open_seconds=settings.breaker_open_seconds,
    )
    producer = _StubProducer(fail=True)
    envelope = _envelope()
    for _ in range(settings.breaker_failure_threshold):
        with pytest.raises(RuntimeError):
            await breaker.call(
                kafka.publish_envelope, producer, envelope, topic="t"
            )
    assert breaker.state == "open"
    with pytest.raises(BreakerOpenError):
        await breaker.call(kafka.publish_envelope, producer, envelope, topic="t")


async def test_relay_breaker_recovers_via_half_open() -> None:
    breaker = CircuitBreaker(failure_threshold=1, open_seconds=0.0)
    producer = _StubProducer(fail=True)
    envelope = _envelope()
    with pytest.raises(RuntimeError):
        await breaker.call(kafka.publish_envelope, producer, envelope, topic="t")
    assert breaker.state == "open"
    # open_seconds=0: проверочная попытка в half_open разрешена немедленно.
    producer.fail = False
    await breaker.call(kafka.publish_envelope, producer, envelope, topic="t")
    assert breaker.state == "closed"


def test_default_relay_breaker_registered() -> None:
    assert relay_breaker.failure_threshold == settings.breaker_failure_threshold


async def test_producer_lifecycle_stub() -> None:
    producer = _StubProducer()
    await producer.start()
    await producer.stop()
    assert producer.started and producer.stopped
