"""Pydantic-схемы заказов.

Валидация выполняется на границе API: количество позиции (1..``item_max_quantity``),
минимум одна позиция, максимум позиций (``order_max_items``), дубликаты
``product_id`` в одном заказе → ошибка валидации (тот же продукт — одним
позиалом с суммированным количеством). Сумма заказа производная
(``SUM(quantity * unit_price)``), вычисляется при сериализации.
"""

import uuid
from datetime import datetime
from decimal import Decimal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from app.config import settings


class OrderItemCreate(BaseModel):
    """Позиция в запросе создания заказа.

    Атрибуты:
        product_id: Продукт каталога (валидация существования — против Catalog).
        quantity: Количество (1..``item_max_quantity``).
    """

    product_id: uuid.UUID
    quantity: int = Field(..., gt=0, le=settings.item_max_quantity)


class OrderCreate(BaseModel):
    """Запрос создания заказа: минимум одна позиция, максимум — лимит настроек.

    Дубликат ``product_id`` запрещён (422): тот же продукт подаётся одним
    позиалом с суммированным количеством — пары (order, sku) уникальны
    по построению (design D6).
    """

    items: list[OrderItemCreate] = Field(..., min_length=1)
    currency: str = Field(default="RUB", pattern=r"^[A-Z]{3}$")

    @model_validator(mode="after")
    def _validate_items(self) -> "OrderCreate":
        if len(self.items) > settings.order_max_items:
            raise ValueError(
                f"order must not contain more than {settings.order_max_items} items"
            )
        seen: set[uuid.UUID] = set()
        for item in self.items:
            if item.product_id in seen:
                raise ValueError(
                    f"duplicate product_id: {item.product_id}; "
                    "submit the same product as one item with the summed quantity"
                )
            seen.add(item.product_id)
        return self


class OrderItemResponse(BaseModel):
    """Позиция заказа в ответах API (снимки sku/цены на момент размещения)."""

    id: uuid.UUID
    product_id: uuid.UUID
    sku: str
    quantity: int
    unit_price: Decimal

    model_config = ConfigDict(from_attributes=True)

    @field_validator("unit_price", mode="before")
    @classmethod
    def _price_to_str(cls, v: object) -> object:
        return str(v)


class OrderResponse(BaseModel):
    """Заказ в ответах API; ``total`` — производная сумма позиций."""

    id: uuid.UUID
    user_id: uuid.UUID
    status: str
    currency: str
    failure_reason: str | None
    total: Decimal
    items: list[OrderItemResponse]
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)

    @field_validator("total", mode="before")
    @classmethod
    def _total_to_str(cls, v: object) -> object:
        return str(v)


class OrderListResponse(BaseModel):
    """Пагинированный список заказов (newest first, только свои)."""

    total: int
    limit: int
    offset: int
    items: list[OrderResponse]


class EmptyBody(BaseModel):
    """Пустое тело запроса complete/cancel (эндпоинты не принимают полей)."""
