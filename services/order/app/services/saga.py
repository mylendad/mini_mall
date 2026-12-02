"""Сервис переходов саги заказов (обработка исходов Inventory).

Каждый исход обрабатывается идемпотентно по ``event_id``: строка
``processed_events`` вставляется в той же транзакции, что и охраняемый
переход статуса заказа (design D3/D4). Повторная доставка — уникальное
нарушение, доставка аккается без обработки. События заказа
(``order.reserved``/``order.completed``/...) пишутся в outbox в той же
транзакции, что и переход.
"""

from __future__ import annotations

import uuid

import structlog
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.metrics import (
    orders_cancelled_total,
    orders_completed_total,
    orders_failed_total,
    saga_outcomes_consumed_total,
)
from app.models.saga import ProcessedEvent
from app.repositories.order_repo import OrderRepository
from app.services.events import (
    ORDER_CANCELLED,
    ORDER_COMPLETED,
    ORDER_FAILED,
    ORDER_RESERVED,
    enqueue_event,
    order_event_envelope,
)

logger = structlog.get_logger()

# Исходы Inventory (контракт inventory-service).
RESERVED = "inventory.reserved"
RESERVATION_FAILED = "inventory.reservation_failed"
CONFIRMED = "inventory.confirmed"
RELEASED = "inventory.released"
RESERVATION_EXPIRED = "inventory.reservation.expired"

_REASON_RESERVATION_FAILED = "reservation failed"
_REASON_RESERVATION_EXPIRED = "reservation expired"
_REASON_RESERVATION_TIMEOUT = "no reservation outcome within watchdog max age"


class SagaOutcomeHandler:
    """Обрабатывает исходы саги и ведёт переходы статусов заказа.

    Параметры:
        db: Асинхронная сессия SQLAlchemy (одна на исход).
    """

    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = OrderRepository(db)

    async def handle(
        self,
        event_id: uuid.UUID,
        event_type: str,
        payload: dict,
        *,
        correlation_id: uuid.UUID | None = None,
    ) -> bool:
        """Обрабатывает один исход; ``True`` — акать offset.

        Повторная доставка (уникальный ``event_id``) возвращает ``True``
        без повторной обработки. Исход для неизвестного заказа логируется
        наблюдаемо, записывается в ``processed_events`` и аккается —
        цикл потребителя не падает. Устаревшие пары «исход ↔ статус» —
        записанные no-op без изменения состояния.
        """
        self.db.add(ProcessedEvent(event_id=event_id))
        saga_outcomes_consumed_total.labels(event_type=event_type).inc()
        try:
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            logger.info("saga.outcome_duplicate", event_id=str(event_id))
            return True

        # Контракт Inventory: order_id приходит в payload команды, а исходы
        # резерва несут владельца как ``holder_ref`` (= order id).
        order_id_raw = payload.get("order_id") or payload.get("holder_ref")
        if not order_id_raw:
            await self._record_noop(event_id, event_type, reason="missing order_id")
            return True
        try:
            order_id = uuid.UUID(str(order_id_raw))
        except ValueError:
            await self._record_noop(event_id, event_type, reason="invalid order_id")
            return True

        order = await self.repo.get_by_id(order_id)
        if order is None:
            logger.warning(
                "saga.outcome_unknown_order",
                event_id=str(event_id),
                event_type=event_type,
                order_id=str(order_id),
            )
            await self.db.commit()
            return True

        if event_type == RESERVED:
            await self._reserved(order, correlation_id)
        elif event_type == RESERVATION_FAILED:
            await self._failed_simple(
                order, correlation_id, reason=_REASON_RESERVATION_FAILED
            )
        elif event_type == CONFIRMED:
            await self._confirmed(order, correlation_id)
        elif event_type == RELEASED:
            await self._released(order, correlation_id)
        elif event_type == RESERVATION_EXPIRED:
            await self._expired(order, correlation_id)
        else:
            logger.warning(
                "saga.outcome_unknown_type", event_type=event_type
            )
            await self.db.commit()
        return True

    async def _reserved(
        self, order, correlation_id: uuid.UUID | None
    ) -> None:
        """``pending`` → ``reserved`` + событие ``order.reserved``."""
        updated = await self.repo.transition_status(
            order.id, expected="pending", to="reserved"
        )
        if updated is None:
            await self._stale_noop(order, RESERVED)
            return
        await enqueue_event(
            self.db,
            order_event_envelope(ORDER_RESERVED, updated, correlation_id=correlation_id),
            topic=settings.order_events_topic,
        )
        await self.db.commit()

    async def _failed_simple(
        self,
        order,
        correlation_id: uuid.UUID | None,
        *,
        reason: str,
    ) -> None:
        """``pending`` → ``failed`` (резерв не удался; компенсация не нужна)."""
        updated = await self.repo.transition_status(
            order.id,
            expected="pending",
            to="failed",
            failure_reason=reason,
        )
        if updated is None:
            await self._stale_noop(order, RESERVATION_FAILED)
            return
        await enqueue_event(
            self.db,
            order_event_envelope(ORDER_FAILED, updated, correlation_id=correlation_id),
            topic=settings.order_events_topic,
        )
        await self.db.commit()
        orders_failed_total.labels(reason=reason).inc()

    async def _confirmed(
        self, order, correlation_id: uuid.UUID | None
    ) -> None:
        """``completing`` → ``completed`` + событие ``order.completed``."""
        updated = await self.repo.transition_status(
            order.id, expected="completing", to="completed"
        )
        if updated is None:
            await self._stale_noop(order, CONFIRMED)
            return
        await enqueue_event(
            self.db,
            order_event_envelope(
                ORDER_COMPLETED, updated, correlation_id=correlation_id
            ),
            topic=settings.order_events_topic,
        )
        await self.db.commit()
        orders_completed_total.inc()

    async def _released(
        self, order, correlation_id: uuid.UUID | None
    ) -> None:
        """``cancelling`` → ``cancelled`` + событие ``order.cancelled``."""
        updated = await self.repo.transition_status(
            order.id, expected="cancelling", to="cancelled"
        )
        if updated is None:
            await self._stale_noop(order, RELEASED)
            return
        await enqueue_event(
            self.db,
            order_event_envelope(
                ORDER_CANCELLED, updated, correlation_id=correlation_id
            ),
            topic=settings.order_events_topic,
        )
        await self.db.commit()
        orders_cancelled_total.inc()

    async def _expired(
        self, order, correlation_id: uuid.UUID | None
    ) -> None:
        """``reserved``/``completing`` → ``failed`` (склад уже возвращён Inventory).

        Компенсация не нужна; последующий confirm/release — stale no-op.
        """
        updated = None
        for expected in ("reserved", "completing"):
            updated = await self.repo.transition_status(
                order.id,
                expected=expected,
                to="failed",
                failure_reason=_REASON_RESERVATION_EXPIRED,
            )
            if updated is not None:
                break
        if updated is None:
            await self._stale_noop(order, RESERVATION_EXPIRED)
            return
        await enqueue_event(
            self.db,
            order_event_envelope(ORDER_FAILED, updated, correlation_id=correlation_id),
            topic=settings.order_events_topic,
        )
        await self.db.commit()
        orders_failed_total.labels(reason=_REASON_RESERVATION_EXPIRED).inc()

    async def _stale_noop(self, order, event_type: str) -> None:
        """Устаревший исход: состояние не меняется, исход записан, лог наблюдаем."""
        logger.info(
            "saga.outcome_stale",
            order_id=str(order.id),
            event_type=event_type,
            order_status=order.status,
        )
        await self.db.commit()

    async def _record_noop(
        self, event_id: uuid.UUID, event_type: str, *, reason: str
    ) -> None:
        """Некорректный payload: лог, запись в ``processed_events``, ack."""
        logger.warning(
            "saga.outcome_invalid_payload",
            event_id=str(event_id),
            event_type=event_type,
            reason=reason,
        )
        await self.db.commit()
