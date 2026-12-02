"""Постановка событий заказов и команд саги в outbox-очередь.

Запись строки :class:`~app.models.outbox.OrderOutbox` выполняется в той
же транзакции, что и изменение состояния заказа, поэтому откат транзакции
гарантированно не оставляет «фантомных» сообщений. Все конверты — версии
:class:`common.events.EventEnvelope` с ``producer: order-service`` и
пропагируемым ``correlation_id``. Назначение задаётся на строке (design D5):
команды саги → ``inventory.commands``, события заказа → ``order.events``.
"""

from __future__ import annotations

import uuid
from typing import Any

import structlog
from common.events import EventEnvelope
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.outbox import OrderOutbox

logger = structlog.get_logger()

# Команды саги для Inventory (контракт inventory-service).
COMMAND_RESERVE = "reserve"
COMMAND_CONFIRM = "confirm"
COMMAND_RELEASE = "release"

# События заказа (order.events; downstream-потребители появятся позже).
ORDER_CREATED = "order.created"
ORDER_RESERVED = "order.reserved"
ORDER_COMPLETED = "order.completed"
ORDER_CANCELLED = "order.cancelled"
ORDER_FAILED = "order.failed"

EVENT_VERSION = 1


def _current_correlation_id() -> uuid.UUID | None:
    """Возвращает ``correlation_id`` из контекста structlog, если он задан."""
    raw = structlog.contextvars.get_contextvars().get("correlation_id")
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except (ValueError, TypeError):
        return None


def build_envelope(
    event_type: str,
    payload: dict[str, Any],
    *,
    correlation_id: uuid.UUID | None = None,
) -> EventEnvelope:
    """Собирает конверт события заказа (``producer: order-service``)."""
    return EventEnvelope(
        event_id=uuid.uuid4(),
        event_type=event_type,
        event_version=EVENT_VERSION,
        producer=settings.app_name,
        correlation_id=correlation_id or _current_correlation_id() or uuid.uuid4(),
        payload=payload,
    )


def saga_command_envelope(
    command: str,
    *,
    order_id: uuid.UUID,
    items: list[dict[str, Any]],
    correlation_id: uuid.UUID | None = None,
) -> EventEnvelope:
    """Собирает конверт команды саги в точном контракте Inventory.

    Payload: ``event_id``, ``command`` (reserve/confirm/release), ``order_id``,
    ``items`` как ``[{sku, quantity}]``, ``saga_ref`` (= order id) и
    ``correlation_id`` — ровно то, что ожидает потребитель команд Inventory.
    """
    event_id = uuid.uuid4()
    payload: dict[str, Any] = {
        "event_id": str(event_id),
        "command": command,
        "order_id": str(order_id),
        "items": [
            {"sku": item["sku"], "quantity": int(item["quantity"])} for item in items
        ],
        "saga_ref": str(order_id),
    }
    if correlation_id is not None:
        payload["correlation_id"] = str(correlation_id)
    envelope = EventEnvelope(
        event_id=event_id,
        event_type=f"order.{command}",
        event_version=EVENT_VERSION,
        producer=settings.app_name,
        correlation_id=correlation_id or _current_correlation_id() or uuid.uuid4(),
        payload=payload,
    )
    return envelope


def order_event_envelope(
    event_type: str,
    order,
    *,
    correlation_id: uuid.UUID | None = None,
    extra: dict[str, Any] | None = None,
) -> EventEnvelope:
    """Собирает конверт события заказа (``order.created`` и т.п.)."""
    payload: dict[str, Any] = {
        "order_id": str(order.id),
        "user_id": str(order.user_id),
        "status": order.status,
        "currency": order.currency,
        "items": [
            {
                "product_id": str(item.product_id),
                "sku": item.sku,
                "quantity": item.quantity,
                "unit_price": str(item.unit_price),
            }
            for item in order.items
        ],
    }
    if order.failure_reason:
        payload["failure_reason"] = order.failure_reason
    if extra:
        payload.update(extra)
    return build_envelope(event_type, payload, correlation_id=correlation_id)


async def enqueue_event(
    db: AsyncSession, envelope: EventEnvelope, *, topic: str
) -> OrderOutbox:
    """Вставляет строку outbox в текущую транзакцию (без commit).

    Топик назначения задаётся на строке: команды саги публикуются в
    ``inventory.commands``, события заказа — в ``order.events``.
    """
    row = OrderOutbox(
        event_id=envelope.event_id,
        topic=topic,
        envelope=envelope.model_dump(mode="json"),
    )
    db.add(row)
    await db.flush()
    return row
