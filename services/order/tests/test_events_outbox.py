"""Интеграционные тесты outbox-атомарности создания (Testcontainers PG, 4.1).

Созданный заказ имеет обе ``pending``-строки outbox (reserve-команда в
``inventory.commands`` и ``order.created`` в ``order.events``) с уникальными
event_id; откат транзакции не оставляет ни одной строки.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.outbox import OrderOutbox
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.events import (
    COMMAND_RESERVE,
    ORDER_CREATED,
    enqueue_event,
    order_event_envelope,
    saga_command_envelope,
)
from app.services.orders import OrderService

USER = uuid.uuid4()



@pytest.fixture(autouse=True)
def _clean(clean_db):
    yield



class _HappyCatalog(CatalogClient):
    """Каталог-заглушка: один активный продукт."""

    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-A",
            unit_price=Decimal("100.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


async def _pending_rows(db) -> list[OrderOutbox]:
    result = await db.execute(select(OrderOutbox).order_by(OrderOutbox.id))
    return list(result.scalars().all())


async def test_creation_writes_command_and_event_rows(db_session) -> None:
    catalog = _HappyCatalog()
    correlation_id = uuid.uuid4()
    order = await OrderService(db_session, catalog).create(
        user_id=USER,
        payload=OrderCreate(
            items=[OrderItemCreate(product_id=catalog.product.product_id, quantity=2)]
        ),
        correlation_id=correlation_id,
    )
    await db_session.commit()

    rows = await _pending_rows(db_session)
    assert len(rows) == 2
    assert {r.topic for r in rows} == {
        settings.inventory_commands_topic,
        settings.order_events_topic,
    }
    assert {r.status for r in rows} == {"pending"}
    assert len({r.event_id for r in rows}) == 2  # уникальные event_id

    command_row = next(
        r for r in rows if r.topic == settings.inventory_commands_topic
    )
    payload = command_row.envelope["payload"]
    assert payload["command"] == COMMAND_RESERVE
    assert payload["order_id"] == str(order.id)
    assert payload["saga_ref"] == str(order.id)
    assert payload["correlation_id"] == str(correlation_id)
    assert payload["items"] == [{"sku": "SKU-A", "quantity": 2}]
    # Контракт Inventory: конверт несёт свой event_id и в payload.
    assert payload["event_id"] == str(command_row.event_id)

    event_row = next(
        r for r in rows if r.topic == settings.order_events_topic
    )
    assert event_row.envelope["event_type"] == ORDER_CREATED
    assert event_row.envelope["payload"]["order_id"] == str(order.id)


async def test_rollback_leaves_no_outbox_rows(db_session) -> None:
    """Откат транзакции не оставляет ни заказа, ни строк outbox."""
    from sqlalchemy import text

    from app.repositories.order_repo import OrderRepository

    repo = OrderRepository(db_session)
    order = await repo.create_with_items(
        user_id=USER,
        currency="RUB",
        items=[
            {
                "product_id": uuid.uuid4(),
                "sku": "SKU-A",
                "quantity": 1,
                "unit_price": Decimal("100.00"),
            }
        ],
        idempotency_key=None,
    )
    items = [{"sku": "SKU-A", "quantity": 1}]
    await enqueue_event(
        db_session,
        saga_command_envelope(
            COMMAND_RESERVE, order_id=order.id, items=items
        ),
        topic=settings.inventory_commands_topic,
    )
    await enqueue_event(
        db_session,
        order_event_envelope(ORDER_CREATED, order),
        topic=settings.order_events_topic,
    )
    assert len(await _pending_rows(db_session)) == 2
    await db_session.rollback()

    assert await _pending_rows(db_session) == []
    assert (
        await db_session.execute(text("SELECT count(*) FROM orders"))
    ).scalar_one() == 0
