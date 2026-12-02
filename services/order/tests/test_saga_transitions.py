"""Интеграционные тесты переходов саги (Testcontainers PG, задачи 5.1/5.2).

Таблица design D3: каждый исход продвигает заказ ровно в ожидаемом состоянии;
устаревшие пары «исход ↔ статус» — записанные no-op без ошибки; повторная
доставка того же event_id не применяется повторно.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from sqlalchemy import select

from app.config import settings
from app.models.outbox import OrderOutbox
from app.models.saga import ProcessedEvent
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.orders import OrderService
from app.services.saga import (
    CONFIRMED,
    RELEASED,
    RESERVATION_EXPIRED,
    RESERVATION_FAILED,
    RESERVED,
    SagaOutcomeHandler,
)

USER = uuid.uuid4()


class _HappyCatalog(CatalogClient):
    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-SAGA",
            unit_price=Decimal("10.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


async def _create_order(db, *, status: str = "pending"):
    """Создаёт заказ через сервис и приводит к нужному статусу."""
    service = OrderService(db, _HappyCatalog())
    order = await service.create(
        user_id=USER,
        payload=OrderCreate(
            items=[OrderItemCreate(product_id=uuid.uuid4(), quantity=1)]
        ),
        correlation_id=uuid.uuid4(),
    )
    repo = OrderRepository(db)
    path = {
        "pending": [],
        "reserved": [("pending", "reserved")],
        "completing": [("pending", "reserved"), ("reserved", "completing")],
        "cancelling": [("pending", "reserved"), ("reserved", "cancelling")],
        "failed": [("pending", "failed")],
    }
    for expected, to in path[status]:
        updated = await repo.transition_status(order.id, expected=expected, to=to)
        assert updated is not None
    await db.commit()
    return await repo.get_by_id(order.id)


async def _handle(db, event_id: uuid.UUID, event_type: str, payload: dict) -> bool:
    return await SagaOutcomeHandler(db).handle(
        event_id, event_type, payload, correlation_id=uuid.uuid4()
    )


async def test_reserved_transition(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="pending")
    event_id = uuid.uuid4()
    assert await _handle(db_session, event_id, RESERVED, {"order_id": str(order.id)})
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "reserved"
    rows = list(
        (await db_session.execute(
            select(OrderOutbox).where(OrderOutbox.topic == settings.order_events_topic)
        )).scalars()
    )
    reserved_events = [r for r in rows if r.envelope["event_type"] == "order.reserved"]
    assert len(reserved_events) == 1
    assert (await db_session.get(ProcessedEvent, event_id)) is not None


async def test_reservation_failed_terminal_no_compensation(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="pending")
    await _handle(
        db_session, uuid.uuid4(), RESERVATION_FAILED, {"order_id": str(order.id)}
    )
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"
    assert refreshed.failure_reason == "reservation failed"
    # Компенсация не выпускается: команд release/confirm нет.
    command_rows = list(
        (await db_session.execute(
            select(OrderOutbox).where(
                OrderOutbox.topic == settings.inventory_commands_topic
            )
        )).scalars()
    )
    new_commands = [
        r
        for r in command_rows
        if r.envelope["payload"].get("command") in ("release", "confirm")
    ]
    assert new_commands == []


async def test_confirmed_transition(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="completing")
    await _handle(db_session, uuid.uuid4(), CONFIRMED, {"order_id": str(order.id)})
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "completed"
    rows = list(
        (await db_session.execute(
            select(OrderOutbox).where(OrderOutbox.topic == settings.order_events_topic)
        )).scalars()
    )
    assert any(r.envelope["event_type"] == "order.completed" for r in rows)


async def test_released_transition(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="cancelling")
    await _handle(db_session, uuid.uuid4(), RELEASED, {"order_id": str(order.id)})
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "cancelled"
    rows = list(
        (await db_session.execute(
            select(OrderOutbox).where(OrderOutbox.topic == settings.order_events_topic)
        )).scalars()
    )
    assert any(r.envelope["event_type"] == "order.cancelled" for r in rows)


async def test_expired_on_reserved_and_completing(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="reserved")
    await _handle(
        db_session, uuid.uuid4(), RESERVATION_EXPIRED, {"order_id": str(order.id)}
    )
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"
    assert refreshed.failure_reason == "reservation expired"

    order2 = await _create_order(db_session, status="completing")
    await _handle(
        db_session, uuid.uuid4(), RESERVATION_EXPIRED, {"order_id": str(order2.id)}
    )
    refreshed2 = await OrderRepository(db_session).get_by_id(order2.id)
    assert refreshed2.status == "failed"


async def test_stale_outcomes_are_recorded_noops(db_session, clean_db) -> None:
    # inventory.released для уже failed заказа — без изменения состояния.
    order = await _create_order(db_session, status="failed")
    event_id = uuid.uuid4()
    assert await _handle(db_session, event_id, RELEASED, {"order_id": str(order.id)})
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"  # состояние не менялось
    assert (await db_session.get(ProcessedEvent, event_id)) is not None

    # inventory.reserved для already-failed заказа — тоже no-op.
    event_id2 = uuid.uuid4()
    assert await _handle(db_session, event_id2, RESERVED, {"order_id": str(order.id)})
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"
    assert (await db_session.get(ProcessedEvent, event_id2)) is not None


async def test_unknown_order_logged_acked(db_session, clean_db) -> None:
    missing = uuid.uuid4()
    event_id = uuid.uuid4()
    ok = await _handle(db_session, event_id, RESERVED, {"order_id": str(missing)})
    assert ok is True  # ack, цикл не падает
    assert (await db_session.get(ProcessedEvent, event_id)) is not None


async def test_duplicate_event_id_not_reapplied(db_session, clean_db) -> None:
    order = await _create_order(db_session, status="pending")
    order_id = str(order.id)  # id до commit/rollback handler'а
    event_id = uuid.uuid4()
    assert await _handle(db_session, event_id, RESERVED, {"order_id": order_id})
    # Повторная доставка того же event_id: acked без повторной обработки.
    assert await _handle(db_session, event_id, RESERVED, {"order_id": order_id})
    refreshed = await OrderRepository(db_session).get_by_id(uuid.UUID(order_id))
    assert refreshed.status == "reserved"
    rows = list(
        (await db_session.execute(
            select(OrderOutbox).where(OrderOutbox.topic == settings.order_events_topic)
        )).scalars()
    )
    reserved_events = [r for r in rows if r.envelope["event_type"] == "order.reserved"]
    assert len(reserved_events) == 1  # событие заказа не задублировано
