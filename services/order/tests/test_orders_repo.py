"""Интеграционные тесты репозитория заказов (Testcontainers PG, задача 2.4).

Проверяются: create с позициями в одной транзакции, get by id, пагинированный
список владельца (newest first), охраняемый условный UPDATE перехода статуса
(совпадение → новый статус; несовпадение → ноль строк) и поиск по
идемпотентному ключу.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from app.models.orders import Order
from app.repositories.order_repo import OrderRepository


def _item(product_id: uuid.UUID | None = None, price: str = "100.00") -> dict:
    return {
        "product_id": product_id or uuid.uuid4(),
        "sku": "SKU-1",
        "quantity": 2,
        "unit_price": Decimal(price),
    }


async def _make_order(db, user_id: uuid.UUID | None = None) -> Order:
    return await OrderRepository(db).create_with_items(
        user_id=user_id or uuid.uuid4(),
        currency="RUB",
        items=[_item()],
        idempotency_key=None,
    )


async def test_create_with_items_single_transaction(db_session) -> None:
    order = await _make_order(db_session)
    await db_session.commit()
    assert order.saga_ref == str(order.id)
    assert order.status == "pending"
    assert len(order.items) == 1
    assert order.items[0].sku == "SKU-1"
    assert order.items[0].quantity == 2
    assert order.items[0].unit_price == Decimal("100.00")
    # Производная сумма: 2 * 100.00 = 200.00 (никогда не хранится).
    assert order.total == Decimal("200.00")


async def test_get_by_id_roundtrip(db_session) -> None:
    created = await _make_order(db_session)
    await db_session.commit()
    fetched = await OrderRepository(db_session).get_by_id(created.id)
    assert fetched is not None
    assert fetched.id == created.id
    assert len(fetched.items) == 1


async def test_get_by_id_unknown_returns_none(db_session) -> None:
    assert await OrderRepository(db_session).get_by_id(uuid.uuid4()) is None


async def test_list_filtered_by_user_newest_first(db_session) -> None:
    user_a, user_b = uuid.uuid4(), uuid.uuid4()
    first = await _make_order(db_session, user_id=user_a)
    second = await _make_order(db_session, user_id=user_a)
    await _make_order(db_session, user_id=user_b)
    await db_session.commit()

    orders, total = await OrderRepository(db_session).list_for_user(user_a)
    assert total == 2
    assert [o.id for o in orders] == [second.id, first.id]  # newest first

    orders, total = await OrderRepository(db_session).list_for_user(user_b)
    assert total == 1
    assert len(orders) == 1

    # Пагинация.
    page, total = await OrderRepository(db_session).list_for_user(
        user_a, limit=1, offset=1
    )
    assert total == 2
    assert [o.id for o in page] == [first.id]


async def test_guarded_transition_match(db_session) -> None:
    order = await _make_order(db_session)
    await db_session.commit()
    repo = OrderRepository(db_session)
    updated = await repo.transition_status(order.id, expected="pending", to="reserved")
    assert updated is not None
    assert updated.status == "reserved"
    assert updated.failure_reason is None


async def test_guarded_transition_no_match(db_session) -> None:
    order = await _make_order(db_session)
    await db_session.commit()
    repo = OrderRepository(db_session)
    updated = await repo.transition_status(
        order.id, expected="completing", to="completed"
    )
    assert updated is None
    await db_session.refresh(order, ["items"])
    assert order.status == "pending"


async def test_idempotency_key_lookup(db_session) -> None:
    key = str(uuid.uuid4())
    created = await OrderRepository(db_session).create_with_items(
        user_id=uuid.uuid4(),
        currency="RUB",
        items=[_item()],
        idempotency_key=key,
    )
    await db_session.commit()
    found = await OrderRepository(db_session).get_by_idempotency_key(key)
    assert found is not None
    assert found.id == created.id
    assert (
        await OrderRepository(db_session).get_by_idempotency_key("no-such-key")
        is None
    )
