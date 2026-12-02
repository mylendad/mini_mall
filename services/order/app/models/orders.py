"""SQLAlchemy-модели заказов: заказы, позиции, идемпотентность.

PostgreSQL — единственный источник истины заказов. Схема (таблицы,
ограничения, индексы) создаётся миграциями Alembic, никогда на старте
приложения. Сумма заказа производная (``SUM(quantity * unit_price)``) —
никогда не хранится. Домен статусов защищён CHECK-ограничением.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

ORDER_STATUSES = (
    "pending",
    "reserved",
    "completing",
    "cancelling",
    "completed",
    "cancelled",
    "failed",
)
"""Домен статусов саги (design D3): терминальные — completed/cancelled/failed."""


class Order(Base):
    """Модель заказа (строка заказа — одновременно состояние экземпляра саги).

    Атрибуты:
        id: UUID заказа (он же ``saga_ref``).
        user_id: UUID владельца (из доверенного заголовка шлюза; индексировано).
        status: Состояние саги (домен ``ORDER_STATUSES``).
        idempotency_key: Уникальный ключ идемпотентности создания (nullable).
        currency: Валюта заказа (ISO-4217).
        failure_reason: Причина перевода в ``failed`` (nullable).
        saga_ref: Ссылка на экземпляр саги (= id заказа, для паритета конвертов).
        created_at: Время создания (UTC).
        updated_at: Время последнего обновления (UTC).
        items: Позиции заказа (``order_items``).
    """

    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            r"status ~ '^(pending|reserved|completing|cancelling|completed|"
            r"cancelled|failed)$'",
            name="ck_orders_status_domain",
        ),
        Index("ix_orders_user_id", "user_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    idempotency_key: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True
    )
    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    failure_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    saga_ref: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    items: Mapped[list["OrderItem"]] = relationship(
        back_populates="order", cascade="all, delete-orphan", lazy="selectin"
    )

    @property
    def total(self) -> Decimal:
        """Производная сумма заказа (``SUM(quantity * unit_price)``)."""
        return sum(
            (item.quantity * item.unit_price for item in self.items), Decimal(0)
        )


class OrderItem(Base):
    """Модель позиции заказа (снимок sku/цены/валюты на момент размещения).

    Атрибуты:
        id: UUID позиции.
        order_id: Заказ-владелец (FK, индексировано).
        product_id: Продукт каталога (идентичность на момент заказа).
        sku: Снимок артикула (мост к SKU-контракту Inventory).
        quantity: Количество (> 0).
        unit_price: Снимок цены за единицу (> 0).
    """

    __tablename__ = "order_items"
    __table_args__ = (
        CheckConstraint("quantity > 0", name="ck_order_items_quantity_positive"),
        CheckConstraint(
            "unit_price > 0", name="ck_order_items_unit_price_positive"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    order_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("orders.id", ondelete="RESTRICT"),
        nullable=False,
    )
    product_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sku: Mapped[str] = mapped_column(String(64), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)

    order: Mapped[Order] = relationship(back_populates="items")
