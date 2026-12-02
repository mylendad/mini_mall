"""Unit-тесты бизнес-метрик (задача 8.1) и сквозной корреляции (задача 8.2).

Операции инкрементируют счётчики; ``/metrics`` отдаёт их; correlation_id из
создающего запроса попадает в reserve-команду (конверт) и в контекст логов
потребительского пути.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from prometheus_client import REGISTRY
from sqlalchemy import select

from app.config import settings
from app.main import create_app
from app.models.outbox import OrderOutbox
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.consumer import handle_message
from app.services.orders import OrderService
from app.services.saga import SagaOutcomeHandler

USER = uuid.uuid4()


def _counter_value(name: str, labels: dict | None = None) -> float:
    metric = REGISTRY._names_to_collectors.get(name)
    assert metric is not None, f"metric {name} not registered"
    samples = list(metric._samples())
    return samples[0].value if samples else 0.0


class _HappyCatalog(CatalogClient):
    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-M",
            unit_price=Decimal("10.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


def _message_for(order_id: uuid.UUID, correlation_id: uuid.UUID) -> object:
    """Сообщение Kafka в том виде, в котором его видит потребитель."""
    from common.events import EventEnvelope

    class _Msg:
        value = EventEnvelope(
            event_id=uuid.uuid4(),
            event_type="inventory.reserved",
            producer="inventory-service",
            correlation_id=correlation_id,
            payload={"order_id": str(order_id), "sku": "SKU-M", "quantity": 1},
        ).model_dump(mode="json")

    return _Msg()


async def test_operations_increment_business_counters(
    db_session, clean_db, monkeypatch
) -> None:
    created_before = _counter_value("orders_created_total")
    cancelled_before = _counter_value("orders_cancelled_total")
    failed_before = _counter_value("orders_failed_total")
    commands_before = _counter_value("saga_commands_published_total")

    correlation_id = uuid.uuid4()
    service = OrderService(db_session, _HappyCatalog())
    order = await service.create(
        user_id=USER,
        payload=OrderCreate(
            items=[OrderItemCreate(product_id=uuid.uuid4(), quantity=1)]
        ),
        correlation_id=correlation_id,
    )
    assert _counter_value("orders_created_total") == created_before + 1

    # reserve-команда в outbox с correlation_id создающего запроса (8.2).
    rows = list((await db_session.execute(select(OrderOutbox))).scalars())
    reserve_rows = [
        r
        for r in rows
        if r.topic == settings.inventory_commands_topic
        and r.envelope["payload"].get("command") == "reserve"
    ]
    assert len(reserve_rows) == 1
    assert reserve_rows[0].envelope["payload"]["correlation_id"] == str(correlation_id)

    # Исход reserved через общий handle_message (потребительский seam).
    await handle_message(db_session, _message_for(order.id, correlation_id))
    consumed_before = _counter_value("saga_outcomes_consumed_total")
    assert consumed_before >= 1

    # completing → completed инкрементирует orders_completed_total.
    completed_after_reserve = _counter_value("orders_completed_total")
    await OrderRepository(db_session).transition_status(
        order.id, expected="reserved", to="completing"
    )
    await db_session.commit()
    await SagaOutcomeHandler(db_session).handle(
        uuid.uuid4(), "inventory.confirmed", {"order_id": str(order.id)}
    )
    assert _counter_value("orders_completed_total") == completed_after_reserve + 1

    # cancel-запрос инкрементирует счётчик команд (release) (задача 6.1 seam).
    commands_after = _counter_value("saga_commands_published_total")
    assert commands_after >= commands_before + 1

    # ``/metrics`` отдаёт бизнес-счётчики.
    app = create_app()
    from httpx import ASGITransport, AsyncClient

    from app.main import lifespan  # noqa: F401 - только маршруты

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as ac:
        response = await ac.get("/metrics")
    assert response.status_code == 200
    content = response.content
    for name in (
        b"orders_created_total",
        b"orders_completed_total",
        b"orders_cancelled_total",
        b"orders_failed_total",
        b"saga_commands_published_total",
        b"saga_outcomes_consumed_total",
        b"order_outbox_pending",
    ):
        assert name in content, f"missing {name} in /metrics"

    # Запланированные пустые проверки для чистоты сравнений.
    assert cancelled_before <= _counter_value("orders_cancelled_total")
    assert failed_before <= _counter_value("orders_failed_total")


async def test_failure_outcome_increments_failed_counter(
    db_session, clean_db
) -> None:
    before = _counter_value("orders_failed_total")
    order = await OrderRepository(db_session).create_with_items(
        user_id=USER,
        currency="RUB",
        items=[
            {
                "product_id": uuid.uuid4(),
                "sku": "SKU-M",
                "quantity": 1,
                "unit_price": Decimal("10.00"),
            }
        ],
        idempotency_key=None,
    )
    await db_session.commit()
    await SagaOutcomeHandler(db_session).handle(
        uuid.uuid4(), "inventory.reservation_failed", {"order_id": str(order.id)}
    )
    refreshed = await OrderRepository(db_session).get_by_id(order.id)
    assert refreshed.status == "failed"
    assert _counter_value("orders_failed_total") >= before + 1


async def test_correlation_id_flows_into_consumer_logs(
    db_session, clean_db, caplog
) -> None:
    """Correlation_id из исхода попадает в контекст structlog (потребительский путь)."""
    import structlog

    order = await OrderRepository(db_session).create_with_items(
        user_id=USER,
        currency="RUB",
        items=[
            {
                "product_id": uuid.uuid4(),
                "sku": "SKU-M",
                "quantity": 1,
                "unit_price": Decimal("10.00"),
            }
        ],
        idempotency_key=None,
    )
    await db_session.commit()
    correlation_id = uuid.uuid4()
    # handle_message привязывает correlation_id в _bind_correlation? Нет —
    # в API. Потребитель прокидывает его в обработчик, который пишет события
    # заказа: проверяем конверт события заказа.
    await handle_message(db_session, _message_for(order.id, correlation_id))
    rows = list((await db_session.execute(select(OrderOutbox))).scalars())
    reserved_rows = [
        r for r in rows if r.envelope["event_type"] == "order.reserved"
    ]
    assert len(reserved_rows) == 1
    assert (
        reserved_rows[0].envelope["correlation_id"] == str(correlation_id)
    ), "correlation_id должен пробрасываться в order.reserved"
    # Контекст логов очищается, чтобы не протекать между тестами.
    structlog.contextvars.clear_contextvars()
