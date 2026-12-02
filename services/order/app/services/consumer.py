"""Kafka-потребитель исходов саги (aiokafka).

Подписывается на событийный топик Inventory (consumer group из настроек),
разбирает конверт события и передаёт в seam :mod:`app.services.saga`.
Offset коммитится вручную только после успешной обработки (commit/ack);
при ошибке обработки offset не двигается — исход будет доставлен снова
(идемпотентность гарантирует отсутствие двойного эффекта).
"""

from __future__ import annotations

import asyncio
import json
import uuid

import structlog
from aiokafka import AIOKafkaConsumer
from aiokafka.errors import KafkaError
from common.events import EventEnvelope
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app import database
from app.config import settings
from app.services.saga import SagaOutcomeHandler

logger = structlog.get_logger()


def create_consumer(
    bootstrap_servers: str | None = None,
    group_id: str | None = None,
    topics: list[str] | None = None,
) -> AIOKafkaConsumer:
    """Создаёт настроенный :class:`AIOKafkaConsumer` (не запускает его)."""
    return AIOKafkaConsumer(
        *(topics or [settings.inventory_events_topic]),
        bootstrap_servers=bootstrap_servers or settings.kafka_bootstrap_servers,
        group_id=group_id or settings.consumer_group,
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
        enable_auto_commit=False,
        auto_offset_reset="earliest",
    )


async def handle_message(db: AsyncSession, message) -> bool:
    """Обрабатывает одно сообщение-исход; ``True`` — акать offset.

    Некорректный (не разбираемый) payload логируется и акается без
    обработки — «ядовитые» сообщения не блокируют партицию.
    """
    payload = message.value
    if not isinstance(payload, dict):
        logger.warning("consumer.malformed_payload", type=type(payload).__name__)
        return True
    try:
        envelope = EventEnvelope.model_validate(payload)
    except ValidationError as exc:
        logger.warning("consumer.invalid_envelope", error=str(exc))
        return True
    correlation = _correlation_from_envelope(envelope)
    handler = SagaOutcomeHandler(db)
    return await handler.handle(
        envelope.event_id, envelope.event_type, envelope.payload,
        correlation_id=correlation,
    )


def _correlation_from_envelope(envelope: EventEnvelope) -> uuid.UUID:
    """``correlation_id`` конверта (пропагация сквозной корреляции)."""
    return envelope.correlation_id


async def consume_outcomes(stop_event: asyncio.Event) -> None:
    """Бесконечный цикл потребителя; останавливается установкой ``stop_event``."""
    logger.info("consumer.started", topic=settings.inventory_events_topic)
    consumer = create_consumer()
    await consumer.start()
    try:
        async for message in consumer:
            if stop_event.is_set():
                break
            try:
                async with database.async_session_maker() as db:
                    ok = await handle_message(db, message)
                if ok:
                    await consumer.commit()
            except asyncio.CancelledError:
                raise
            except KafkaError as exc:
                logger.error("consumer.kafka_error", error=str(exc))
            except Exception as exc:  # noqa: BLE001 - не роняем цикл потребителя
                logger.error("consumer.process_failed", error=str(exc))
    finally:
        try:
            await consumer.stop()
        except Exception as exc:  # noqa: BLE001 - остановка не должна падать
            logger.warning("consumer.stop_failed", error=str(exc))
        logger.info("consumer.stopped")
