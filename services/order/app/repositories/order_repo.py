"""Репозиторий заказов: атомарные операции и охраняемые переходы статусов.

Все изменения статуса — один SQL-запрос с условием в WHERE
(``WHERE id = :id AND status = :expected``; минимальное окно блокировки,
незаконные переходы невозможны по построению). Коммит — во владении
сервисного слоя; ``flush`` выполняется здесь.
"""

import uuid

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.orders import Order, OrderItem


class OrderRepository:
    """Работа с моделями :class:`Order` и :class:`OrderItem`.

    Параметры:
        db: Асинхронная сессия SQLAlchemy (обычно из ``Depends(get_db)``).
    """

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_with_items(
        self,
        *,
        user_id: uuid.UUID,
        currency: str,
        items: list[dict],
        idempotency_key: str | None,
    ) -> Order:
        """Создаёт заказ с позициями в одной транзакции (``flush`` без commit).

        Параметры:
            items: Снимки позиций (``product_id``/``sku``/``quantity``/
                ``unit_price``); значения валидированы сервисным слоем.
        """
        order = Order(
            user_id=user_id,
            status="pending",
            idempotency_key=idempotency_key,
            currency=currency,
            saga_ref="",
        )
        self.db.add(order)
        await self.db.flush()
        # ``saga_ref`` = id заказа (stored for envelope parity, design D2):
        # второй flush после присвоения PK.
        order.saga_ref = str(order.id)
        for item in items:
            self.db.add(
                OrderItem(
                    order_id=order.id,
                    product_id=item["product_id"],
                    sku=item["sku"],
                    quantity=item["quantity"],
                    unit_price=item["unit_price"],
                )
            )
        await self.db.flush()
        await self.db.refresh(order, ["items"])
        return order

    async def get_by_id(self, order_id: uuid.UUID) -> Order | None:
        """Возвращает заказ с позициями по UUID или ``None``."""
        result = await self.db.execute(
            select(Order).where(Order.id == order_id)
        )
        return result.scalars().first()

    async def get_by_idempotency_key(self, key: str) -> Order | None:
        """Возвращает заказ по ключу идемпотентности или ``None``."""
        result = await self.db.execute(
            select(Order).where(Order.idempotency_key == key)
        )
        return result.scalars().first()

    async def list_for_user(
        self,
        user_id: uuid.UUID,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[list[Order], int]:
        """Пагинированный список заказов владельца, newest first.

        Возвращает:
            Кортеж ``(заказы, общее число заказов владельца)``.
        """
        stmt = (
            select(Order)
            .where(Order.user_id == user_id)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(limit)
            .offset(offset)
        )
        orders = list((await self.db.execute(stmt)).scalars().all())
        total = (
            await self.db.execute(
                select(func.count())
                .select_from(Order)
                .where(Order.user_id == user_id)
            )
        ).scalar_one()
        return orders, int(total)

    async def transition_status(
        self,
        order_id: uuid.UUID,
        *,
        expected: str,
        to: str,
        failure_reason: str | None = None,
    ) -> Order | None:
        """Охраняемый переход статуса одним условным UPDATE (design D3).

        ``UPDATE orders SET status = :to, failure_reason = :reason
        WHERE id = :id AND status = :expected`` — ноль совпавших строк
        означает «заказ не в ожидаемом состоянии» (``None``; API → 409,
        потребитель исходов → stale no-op). ``flush`` без commit.
        """
        result = await self.db.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == expected)
            .values(status=to, failure_reason=failure_reason)
            .returning(Order.id)
        )
        if result.first() is None:
            return None
        order = await self.get_by_id(order_id)
        await self.db.refresh(order, ["items"])
        return order
