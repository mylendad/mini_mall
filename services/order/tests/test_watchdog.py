"""Интеграционные тесты задания-сторожа (Testcontainers PG, задача 7.1).

Устаревший ``pending``-заказ → ``failed`` с таймаут-причиной + команда
``release`` в outbox одной транзакцией; свежий ``pending``-заказ не тронут;
поздний ``inventory.reserved`` для уже-failed заказа — записанный no-op
(задача 7.3).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import select

from app.config import settings
from app.models.orders import Order
from app.models.outbox import OrderOutbox
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.orders import OrderService
from app.services.saga import RESERVED, SagaOutcomeHandler
from app.services.watchdog import process_stale_batch, select_stale_stmt

USER = uuid.uuid4()
_FAILURE_REASON = "no reservation outcome within watchdog max age"


class _HappyCatalog(CatalogClient):
    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-WD",
            unit_price=Decimal("10.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


async def _create_order(db, *, created_at: datetime) -> Order:
    """Создаёт заказ через сервис и подменяет created_at (эмуляция старости)."""
    service = OrderService(db, _HappyCatalog())
    order = await service.create(
        user_id=USER,
        payload=OrderCreate(
            items=[OrderItemCreate(product_id=uuid.uuid4(), quantity=1)]
        ),
        correlation_id=uuid.uuid4(),
    )
    order.created_at = created_at
    order.updated_at = created_at
    await db.commit()
    return await OrderRepository(db).get_by_id(order.id)


async def _release_commands(db) -> list[OrderOutbox]:
    rows = list(
        (await db.execute(
            select(OrderOutbox).where(
                OrderOutbox.topic == settings.inventory_commands_topic
            )
        )).scalars()
    )
    return [r for r in rows if r.envelope["payload"].get("command") == "release"]


async def test_watchdog_fails_stale_pending_and_compensates(
    db_session, clean_db
) -> None:
    now = datetime.now(UTC)
    stale = await _create_order(
        db_session, created_at=now - timedelta(seconds=settings.pending_watchdog_max_age + 1)
    )
    fresh = await _create_order(db_session, created_at=now)

    processed = await process_stale_batch(db_session, now=now)
    await db_session.commit()

    assert processed == 1
    failed = await OrderRepository(db_session).get_by_id(stale.id)
    assert failed.status == "failed"
    assert failed.failure_reason == _FAILURE_REASON

    untouched = await OrderRepository(db_session).get_by_id(fresh.id)
    assert untouched.status == "pending"

    commands = await _release_commands(db_session)
    assert len(commands) == 1
    payload = commands[0].envelope["payload"]
    assert payload["command"] == "release"
    assert payload["order_id"] == str(stale.id)
    assert payload["saga_ref"] == str(stale.id)
    assert payload["items"] == [{"sku": "SKU-WD", "quantity": 1}]


async def test_watchdog_select_only_stale(db_session, clean_db) -> None:
    """SELECT-выражение сторожа не выбирает свежие и не-pending заказы."""
    now = datetime.now(UTC)
    old = await _create_order(
        db_session, created_at=now - timedelta(seconds=settings.pending_watchdog_max_age + 1)
    )
    reserved_old = await _create_order(
        db_session, created_at=now - timedelta(seconds=settings.pending_watchdog_max_age + 1)
    )
    await OrderRepository(db_session).transition_status(
        reserved_old.id, expected="pending", to="reserved"
    )
    await db_session.commit()

    stmt = select_stale_stmt(now=now, max_age_seconds=settings.pending_watchdog_max_age, limit=100)
    picked = list((await db_session.execute(stmt)).scalars())
    assert [o.id for o in picked] == [old.id]


async def test_late_reserved_after_watchdog_is_noop(db_session, clean_db) -> None:
    """Поздний ``inventory.reserved`` для сторож-failed заказа — записанный no-op."""
    now = datetime.now(UTC)
    order = await _create_order(
        db_session, created_at=now - timedelta(seconds=settings.pending_watchdog_max_age + 1)
    )
    await process_stale_batch(db_session, now=now)
    await db_session.commit()

    event_id = uuid.uuid4()
    ok = await SagaOutcomeHandler(db_session).handle(
        event_id, RESERVED, {"order_id": str(order.id)}
    )
    assert ok is True
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"  # состояние не менялось
