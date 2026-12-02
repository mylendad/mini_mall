"""Сервис заказов: жизненный цикл и оркестрация саги.

Границы транзакций: создание — валидация против Catalog (без записи при
отклонении), затем заказ + команда ``reserve`` + событие ``order.created``
в одной транзакции. Переходы статусов — охраняемые условные UPDATE
(design D3); терминальные статусы наступают только от исходов Inventory,
не от API-запросов. Идемпотентность создания — по ``Idempotency-Key``
(уникальное ограничение БД как backstop для конкурентных дублей).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from common.errors import ErrorCode, error_detail
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.metrics import orders_created_total, saga_commands_published_total
from app.models.orders import Order
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate
from app.services.catalog_client import CatalogClient
from app.services.events import (
    COMMAND_CONFIRM,
    COMMAND_RELEASE,
    COMMAND_RESERVE,
    ORDER_CREATED,
    enqueue_event,
    order_event_envelope,
    saga_command_envelope,
)


class OrderService:
    """Жизненный цикл заказов (create/get/list/complete/cancel).

    Параметры:
        db: Асинхронная сессия SQLAlchemy.
        catalog: HTTP-клиент Catalog (валидация продуктов).
    """

    def __init__(self, db: AsyncSession, catalog: CatalogClient):
        self.db = db
        self.repo = OrderRepository(db)
        self.catalog = catalog

    async def create(
        self,
        *,
        user_id: uuid.UUID,
        payload: OrderCreate,
        idempotency_key: str | None = None,
        correlation_id: uuid.UUID | None = None,
    ) -> Order:
        """Создаёт заказ: валидация Catalog → снимки → заказ + команда reserve.

        Всякое отклонение (продукт не найден/неактивен, Catalog недоступен)
        не оставляет заказа. Повтор с тем же ``Idempotency-Key`` возвращает
        исходный заказ с его текущим состоянием.
        """
        if idempotency_key:
            existing = await self.repo.get_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing

        snapshots = await self._snapshot_items(payload.items)

        try:
            order = await self.repo.create_with_items(
                user_id=user_id,
                currency=payload.currency,
                items=snapshots,
                idempotency_key=idempotency_key,
            )
        except IntegrityError:
            # Конкурентный дубль идемпотентного ключа: уникальный backstop.
            await self.db.rollback()
            existing = (
                await self.repo.get_by_idempotency_key(idempotency_key or "")
            )
            if existing is not None:
                return existing
            raise

        items = [
            {"sku": item.sku, "quantity": item.quantity} for item in order.items
        ]
        await enqueue_event(
            self.db,
            saga_command_envelope(
                COMMAND_RESERVE,
                order_id=order.id,
                items=items,
                correlation_id=correlation_id,
            ),
            topic=settings.inventory_commands_topic,
        )
        saga_commands_published_total.labels(command=COMMAND_RESERVE).inc()
        await enqueue_event(
            self.db,
            order_event_envelope(ORDER_CREATED, order, correlation_id=correlation_id),
            topic=settings.order_events_topic,
        )
        await self.db.commit()
        orders_created_total.inc()
        return order

    async def _snapshot_items(self, items) -> list[dict]:
        """Валидирует все позиции против Catalog (design D7).

        Исключения:
            HTTPException(404): ``PRODUCT_NOT_FOUND`` — продукта нет.
            HTTPException(422): продукт неактивен (``VALIDATION_ERROR``).
            CatalogUnavailable → 503 прокидывается выше (перехватывает API).
        """
        snapshots: list[dict] = []
        for item in items:
            product = await self.catalog.fetch_product(item.product_id)
            if product is None:
                raise HTTPException(
                    status_code=ErrorCode.PRODUCT_NOT_FOUND.status_code,
                    detail=error_detail(
                        ErrorCode.PRODUCT_NOT_FOUND,
                        details={"product_id": str(item.product_id)},
                    ),
                )
            if not product.is_active:
                raise HTTPException(
                    status_code=ErrorCode.VALIDATION_ERROR.status_code,
                    detail=error_detail(
                        ErrorCode.VALIDATION_ERROR,
                        message="Product is not active",
                        details={"product_id": str(item.product_id)},
                    ),
                )
            snapshots.append(
                {
                    "product_id": product.product_id,
                    "sku": product.sku,
                    "quantity": item.quantity,
                    "unit_price": product.unit_price,
                }
            )
        return snapshots

    async def get(self, order_id: uuid.UUID, user_id: uuid.UUID) -> Order:
        """Возвращает заказ владельца или ``404`` (чужой = несуществующий)."""
        order = await self.repo.get_by_id(order_id)
        if order is None or order.user_id != user_id:
            raise HTTPException(
                status_code=ErrorCode.ORDER_NOT_FOUND.status_code,
                detail=error_detail(ErrorCode.ORDER_NOT_FOUND),
            )
        return order

    async def list(
        self,
        user_id: uuid.UUID,
        *,
        limit: int,
        offset: int,
    ) -> tuple[list[Order], int]:
        """Пагинированный список заказов владельца (newest first)."""
        limit = min(limit, settings.page_max_limit)
        return await self.repo.list_for_user(user_id, limit=limit, offset=offset)

    async def complete(
        self,
        order_id: uuid.UUID,
        *,
        user_id: uuid.UUID,
        correlation_id: uuid.UUID | None = None,
    ) -> Order:
        """``reserved`` → ``completing`` + команда ``confirm`` (одна транзакция).

        Исключения:
            HTTPException(404): чужой/несуществующий заказ.
            HTTPException(409): ``INVALID_ORDER_STATE`` (не reserved).
        Терминальный статус наступит только от исхода ``inventory.confirmed``.
        """
        return await self._emit_action_command(
            order_id,
            user_id=user_id,
            expected="reserved",
            to="completing",
            command=COMMAND_CONFIRM,
            correlation_id=correlation_id,
        )

    async def cancel(
        self,
        order_id: uuid.UUID,
        *,
        user_id: uuid.UUID,
        correlation_id: uuid.UUID | None = None,
    ) -> Order:
        """``reserved`` → ``cancelling`` + команда ``release`` (одна транзакция).

        Компенсация саги: освобождение зарезервированного склада.
        """
        return await self._emit_action_command(
            order_id,
            user_id=user_id,
            expected="reserved",
            to="cancelling",
            command=COMMAND_RELEASE,
            correlation_id=correlation_id,
        )

    async def _emit_action_command(
        self,
        order_id: uuid.UUID,
        *,
        user_id: uuid.UUID,
        expected: str,
        to: str,
        command: str,
        correlation_id: uuid.UUID | None,
    ) -> Order:
        """Охраняемый переход + команда саги в outbox (одна транзакция)."""
        order = await self.get(order_id, user_id)
        # Статус читаем до rollback: rollback выселяет ORM-объекты.
        current_status = order.status
        if current_status != expected:
            await self.db.rollback()
            raise HTTPException(
                status_code=ErrorCode.INVALID_ORDER_STATE.status_code,
                detail=error_detail(
                    ErrorCode.INVALID_ORDER_STATE,
                    details={"status": current_status},
                ),
            )
        updated = await self.repo.transition_status(
            order_id, expected=expected, to=to
        )
        if updated is None:
            await self.db.rollback()
            raise HTTPException(
                status_code=ErrorCode.INVALID_ORDER_STATE.status_code,
                detail=error_detail(
                    ErrorCode.INVALID_ORDER_STATE,
                    details={"status": current_status},
                ),
            )
        items = [
            {"sku": item.sku, "quantity": item.quantity} for item in updated.items
        ]
        await enqueue_event(
            self.db,
            saga_command_envelope(
                command,
                order_id=order_id,
                items=items,
                correlation_id=correlation_id,
            ),
            topic=settings.inventory_commands_topic,
        )
        saga_commands_published_total.labels(command=command).inc()
        await self.db.commit()
        return updated


def order_total(order: Order) -> Decimal:
    """Производная сумма заказа (единая формула для API и проверок)."""
    return sum(
        (item.quantity * item.unit_price for item in order.items), Decimal(0)
    )
