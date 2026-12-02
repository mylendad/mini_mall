"""Интеграционные тесты создания заказа (Testcontainers PG, задачи 3.2/3.3).

Проверяются: валидация против Catalog (404/422/503 — заказ не создаётся),
201 happy path со снимками и производной суммой, идемпотентность
(Idempotency-Key: последовательный дубль возвращает исходный заказ,
конкурентные дубли создают ровно один заказ).
"""

from __future__ import annotations

import asyncio
import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.errors import CatalogUnavailable
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.orders import OrderService

USER = uuid.uuid4()


async def _orders_count(db: AsyncSession) -> int:
    return (await db.execute(text("SELECT count(*) FROM orders"))).scalar_one()


class _StubCatalog(CatalogClient):
    """Заглушка Catalog-клиента с программным поведением."""

    def __init__(self, products: dict[uuid.UUID, CatalogProduct | str]):
        self._products = products

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct | None:
        outcome = self._products.get(product_id, "missing")
        if outcome == "unavailable":
            raise CatalogUnavailable("catalog is temporarily unavailable")
        if isinstance(outcome, CatalogProduct):
            return outcome
        return None


def _product(product_id: uuid.UUID, sku: str, price: str = "100.00") -> CatalogProduct:
    return CatalogProduct(
        product_id=product_id,
        sku=sku,
        unit_price=Decimal(price),
        currency="RUB",
        is_active=True,
    )


def _payload(*items: tuple[uuid.UUID, int]) -> OrderCreate:
    return OrderCreate(
        items=[OrderItemCreate(product_id=pid, quantity=q) for pid, q in items]
    )


async def test_happy_path_snapshots_and_total(db_session, clean_db) -> None:
    pid1, pid2 = uuid.uuid4(), uuid.uuid4()
    catalog = _StubCatalog(
        {pid1: _product(pid1, "SKU-A", "100.00"), pid2: _product(pid2, "SKU-B", "50.00")}
    )
    order = await OrderService(db_session, catalog).create(
        user_id=USER,
        payload=_payload((pid1, 2), (pid2, 1)),
        correlation_id=uuid.uuid4(),
    )
    await db_session.commit()
    assert order.status == "pending"
    assert [i.sku for i in order.items] == ["SKU-A", "SKU-B"]
    assert [i.unit_price for i in order.items] == [Decimal("100.00"), Decimal("50.00")]
    assert order.total == Decimal("250.00")
    assert order.saga_ref == str(order.id)


async def test_nonexistent_product_404_no_order(db_session, clean_db) -> None:
    pid = uuid.uuid4()
    catalog = _StubCatalog({})  # всё missing
    with pytest.raises(HTTPException) as exc:
        await OrderService(db_session, catalog).create(
            user_id=USER, payload=_payload((pid, 1))
        )
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "PRODUCT_NOT_FOUND"
    # Ни заказа не осталось.
    assert await _orders_count(db_session) == 0


async def test_inactive_product_422_no_order(db_session, clean_db) -> None:
    pid = uuid.uuid4()
    product = _product(pid, "SKU-A")
    product.is_active = False
    catalog = _StubCatalog({pid: product})
    with pytest.raises(HTTPException) as exc:
        await OrderService(db_session, catalog).create(
            user_id=USER, payload=_payload((pid, 1))
        )
    assert exc.value.status_code == 422
    assert await _orders_count(db_session) == 0


async def test_catalog_unavailable_503_no_order(db_session, clean_db) -> None:
    pid = uuid.uuid4()
    catalog = _StubCatalog({pid: "unavailable"})
    with pytest.raises(CatalogUnavailable):
        await OrderService(db_session, catalog).create(
            user_id=USER, payload=_payload((pid, 1))
        )
    assert await _orders_count(db_session) == 0


async def test_idempotent_duplicate_returns_original(db_session, clean_db) -> None:
    pid = uuid.uuid4()
    catalog = _StubCatalog({pid: _product(pid, "SKU-A")})
    key = str(uuid.uuid4())
    first = await OrderService(db_session, catalog).create(
        user_id=USER, payload=_payload((pid, 1)), idempotency_key=key
    )
    await db_session.commit()
    # Переводим в reserved, чтобы убедиться: дубль возвращает текущее состояние.
    await OrderRepository(db_session).transition_status(
        first.id, expected="pending", to="reserved"
    )
    await db_session.commit()

    second = await OrderService(db_session, catalog).create(
        user_id=USER, payload=_payload((pid, 1)), idempotency_key=key
    )
    assert second.id == first.id
    assert second.status == "reserved"


async def test_concurrent_duplicates_create_exactly_one(
    db_session, db_engine, clean_db
) -> None:
    pid = uuid.uuid4()
    catalog = _StubCatalog({pid: _product(pid, "SKU-A")})
    key = str(uuid.uuid4())

    async def submit() -> uuid.UUID | None:
        # Независимые сессии/соединения: конкурентные клиенты.
        session = async_sessionmaker(db_engine, expire_on_commit=False)()
        try:
            service = OrderService(session, catalog)
            order = await service.create(
                user_id=USER, payload=_payload((pid, 1)), idempotency_key=key
            )
            await session.commit()
            return order.id
        except HTTPException:
            await session.rollback()
            return None
        finally:
            await session.close()

    results = await asyncio.gather(submit(), submit())
    ids = [r for r in results if r is not None]
    # Ровно один заказ: оба ответа ссылаются на один и тот же id.
    assert len(set(ids)) == 1
    assert await _orders_count(db_session) == 1
