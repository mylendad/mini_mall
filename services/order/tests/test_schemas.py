"""Unit-тесты Pydantic-схем заказов (задача 2.3).

Границы валидации: пустой список позиций, дубликат product_id, количество
0/101 (вне 1..100), слишком длинный список позиций → ошибка валидации.
"""

from __future__ import annotations

import uuid

import pytest
from pydantic import ValidationError

from app.schemas.orders import EmptyBody, OrderCreate


def _item(quantity: int = 1, product_id: uuid.UUID | None = None) -> dict:
    return {
        "product_id": str(product_id or uuid.uuid4()),
        "quantity": quantity,
    }


def test_valid_create() -> None:
    payload = {"items": [_item(), _item()], "currency": "RUB"}
    parsed = OrderCreate.model_validate(payload)
    assert len(parsed.items) == 2
    assert parsed.currency == "RUB"


def test_empty_items_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderCreate.model_validate({"items": []})


def test_duplicate_product_id_rejected() -> None:
    pid = uuid.uuid4()
    with pytest.raises(ValidationError):
        OrderCreate.model_validate(
            {"items": [_item(product_id=pid), _item(product_id=pid)]}
        )


def test_quantity_zero_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderCreate.model_validate({"items": [_item(quantity=0)]})


def test_quantity_over_max_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderCreate.model_validate({"items": [_item(quantity=101)]})


def test_oversized_item_list_rejected() -> None:
    with pytest.raises(ValidationError):
        OrderCreate.model_validate({"items": [_item() for _ in range(51)]})


def test_quantity_boundaries_accepted() -> None:
    """Количество 1 и 100 (лимит по умолчанию) — валидны."""
    parsed = OrderCreate.model_validate(
        {"items": [_item(quantity=1), _item(quantity=100)]}
    )
    assert parsed.items[1].quantity == 100


def test_empty_body_schema() -> None:
    EmptyBody.model_validate({})
