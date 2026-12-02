"""Задание-сторож «зависших» ``pending``-заказов.

Asyncio-задача (стартует в ``lifespan``, интервал из настроек) раз в
``pending_watchdog_interval`` выбирает пачку ``pending``-заказов старше
``pending_watchdog_max_age`` (сравнение по часам БД) ``FOR UPDATE SKIP
LOCKED``, охраняемым переходом переводит каждый в ``failed`` с таймаут-причиной
и пишет компенсирующую команду ``release`` в outbox — всё одной транзакцией
на пачку. Компенсация безопасна в любом мире: Inventory трактует release
истёкшего/несуществующего резерва как идемпотентный успех, а release
живого резерва (потерянный исход) — это и есть задолженная компенсация.
``SKIP LOCKED`` пропускает заказ, который конкурентная транзакция прямо
сейчас обрабатывает.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app import database
from app.metrics import (
    saga_commands_published_total,
    watchdog_processed_total,
    watchdog_runs_total,
)
from app.models.orders import Order
from app.repositories.order_repo import OrderRepository
from app.services.events import COMMAND_RELEASE, enqueue_event, saga_command_envelope

logger = structlog.get_logger()

_FAILURE_REASON = "no reservation outcome within watchdog max age"


def select_stale_stmt(*, now: datetime, max_age_seconds: int, limit: int):
    """SELECT-выражение: ``pending``-заказы старше максимального возраста.

    ``FOR UPDATE SKIP LOCKED`` — заказ, который конкурентная транзакция
    прямо сейчас переводит, пропускается и не блокируется.
    """
    cutoff = now - timedelta(seconds=max_age_seconds)
    return (
        select(Order)
        .where(Order.status == "pending", Order.created_at < cutoff)
        .order_by(Order.created_at)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )


async def watchdog_batch(*, limit: int | None = None, now: datetime | None = None) -> int:
    """Один проход сторожа; возвращает число обработанных заказов."""
    now = now or datetime.now(UTC)
    async with database.async_session_maker() as db:
        processed = await process_stale_batch(db, limit=limit, now=now)
        await db.commit()
    if processed:
        logger.info("watchdog.processed", count=processed)
    return processed


async def process_stale_batch(
    db: AsyncSession,
    *,
    limit: int | None = None,
    now: datetime | None = None,
) -> int:
    """Выбирает и обрабатывает пачку устаревших ``pending``-заказов.

    Охраняемый переход в ``failed`` + команда ``release`` в outbox —
    одной транзакцией на пачку (commit — во владении вызывающего кода).
    """
    now = now or datetime.now(UTC)
    stmt = select_stale_stmt(
        now=now,
        max_age_seconds=settings.pending_watchdog_max_age,
        limit=limit or settings.watchdog_batch_size,
    )
    orders = list((await db.execute(stmt)).scalars())
    repo = OrderRepository(db)
    processed = 0
    for order in orders:
        updated = await repo.transition_status(
            order.id,
            expected="pending",
            to="failed",
            failure_reason=_FAILURE_REASON,
        )
        if updated is None:
            continue  # Гонка: статус уже изменился — пропуск.
        items = [
            {"sku": item.sku, "quantity": item.quantity} for item in updated.items
        ]
        await enqueue_event(
            db,
            saga_command_envelope(
                COMMAND_RELEASE,
                order_id=updated.id,
                items=items,
                correlation_id=uuid.UUID(updated.saga_ref),
            ),
            topic=settings.inventory_commands_topic,
        )
        saga_commands_published_total.labels(command=COMMAND_RELEASE).inc()
        processed += 1
    if processed:
        watchdog_processed_total.inc(processed)
    return processed


async def watchdog_job(stop_event: asyncio.Event) -> None:
    """Бесконечный цикл сторожа; останавливается установкой ``stop_event``."""
    logger.info("watchdog.started", interval=settings.pending_watchdog_interval)
    try:
        while not stop_event.is_set():
            try:
                watchdog_runs_total.inc()
                await watchdog_batch()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.error("watchdog.tick_failed", error=str(exc))
            await asyncio.sleep(settings.pending_watchdog_interval)
    finally:
        logger.info("watchdog.stopped")
