"""Интеграционные тесты завершения/отмены (Testcontainers PG, задачи 6.1/6.2).

Проверяются: 200 из ``reserved``, 409 из остальных статусов, 404 для чужого
владельца, ровно одна команда на принятый запрос; терминальный статус —
только по исходу Inventory (outcome-gated).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.config import settings
from app.models.outbox import OrderOutbox
from app.repositories.order_repo import OrderRepository
from app.schemas.orders import OrderCreate, OrderItemCreate
from app.services.catalog_client import CatalogClient, CatalogProduct
from app.services.orders import OrderService

USER = uuid.uuid4()


class _HappyCatalog(CatalogClient):
    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-LIFE",
            unit_price=Decimal("10.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


async def _create_in_status(db, status: str):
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
        "completed": [
            ("pending", "reserved"),
            ("reserved", "completing"),
            ("completing", "completed"),
        ],
        "cancelled": [
            ("pending", "reserved"),
            ("reserved", "cancelling"),
            ("cancelling", "cancelled"),
        ],
        "failed": [("pending", "failed")],
    }
    for expected, to in path[status]:
        assert await repo.transition_status(order.id, expected=expected, to=to)
    await db.commit()
    return order.id


async def _commands(db) -> list[OrderOutbox]:
    return list(
        (await db.execute(
            select(OrderOutbox).where(
                OrderOutbox.topic == settings.inventory_commands_topic
            )
        )).scalars()
    )


@pytest.mark.parametrize(
    "status", ["pending", "completing", "cancelling", "completed", "cancelled", "failed"]
)
async def test_complete_rejected_from_non_reserved(db_session, clean_db, status) -> None:
    order_id = await _create_in_status(db_session, status)
    with pytest.raises(HTTPException) as exc:
        await OrderService(db_session, None).complete(
            uuid.UUID(order_id) if isinstance(order_id, str) else order_id,
            user_id=USER,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "INVALID_ORDER_STATE"


@pytest.mark.parametrize(
    "status", ["pending", "completing", "cancelling", "completed", "cancelled", "failed"]
)
async def test_cancel_rejected_from_non_reserved(db_session, clean_db, status) -> None:
    order_id = await _create_in_status(db_session, status)
    with pytest.raises(HTTPException) as exc:
        await OrderService(db_session, None).cancel(
            uuid.UUID(order_id) if isinstance(order_id, str) else order_id,
            user_id=USER,
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "INVALID_ORDER_STATE"


async def test_complete_and_cancel_from_reserved_emit_one_command(
    db_session, clean_db
) -> None:
    # complete: reserved → completing + confirm-команда.
    order_id = await _create_in_status(db_session, "reserved")
    order = await OrderService(db_session, None).complete(order_id, user_id=USER)
    assert order.status == "completing"
    commands = [r for r in await _commands(db_session)]
    confirm_rows = [
        r for r in commands if r.envelope["payload"].get("command") == "confirm"
    ]
    assert len(confirm_rows) == 1
    assert confirm_rows[0].envelope["payload"]["order_id"] == str(order_id)
    assert confirm_rows[0].envelope["payload"]["saga_ref"] == str(order_id)

    # cancel: новый заказ, reserved → cancelling + release-команда.
    order2_id = await _create_in_status(db_session, "reserved")
    order2 = await OrderService(db_session, None).cancel(order2_id, user_id=USER)
    assert order2.status == "cancelling"
    commands = await _commands(db_session)
    release_rows = [
        r for r in commands if r.envelope["payload"].get("command") == "release"
    ]
    assert len(release_rows) == 1
    assert release_rows[0].envelope["payload"]["order_id"] == str(order2_id)
    assert release_rows[0].envelope["payload"]["items"] == [
        {"sku": "SKU-LIFE", "quantity": 1}
    ]


async def test_foreign_owner_gets_404(db_session, clean_db) -> None:
    order_id = await _create_in_status(db_session, "reserved")
    with pytest.raises(HTTPException) as exc:
        await OrderService(db_session, None).complete(order_id, user_id=uuid.uuid4())
    assert exc.value.status_code == 404
    assert exc.value.detail["code"] == "ORDER_NOT_FOUND"


async def test_terminal_state_outcome_gated(db_session, clean_db) -> None:
    """После cancel заказ остаётся ``cancelling`` до исхода ``inventory.released``."""
    order_id = await _create_in_status(db_session, "reserved")
    order = await OrderService(db_session, None).cancel(order_id, user_id=USER)
    assert order.status == "cancelling"  # терминальный статус не наступил
    # Исход Inventory отмены:
    from app.services.saga import SagaOutcomeHandler

    await SagaOutcomeHandler(db_session).handle(
        uuid.uuid4(), "inventory.released", {"order_id": str(order_id)}
    )
    refreshed = await OrderRepository(db_session).get_by_id(order_id)
    assert refreshed.status == "cancelled"

    # Зеркало: completing → completed по inventory.confirmed.
    order2_id = await _create_in_status(db_session, "reserved")
    order2 = await OrderService(db_session, None).complete(order2_id, user_id=USER)
    assert order2.status == "completing"
    await SagaOutcomeHandler(db_session).handle(
        uuid.uuid4(), "inventory.confirmed", {"order_id": str(order2_id)}
    )
    refreshed2 = await OrderRepository(db_session).get_by_id(order2_id)
    assert refreshed2.status == "completed"
