"""Потреблённые исходы саги (идемпотентность потребителя по ``event_id``).

Аналог ``processed_commands`` инвентаря: вставка строки в той же транзакции,
что и охраняемый переход статуса заказа; уникальное нарушение при повторной
доставке означает «исход уже обработан» — доставка аккается без обработки.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import DateTime
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ProcessedEvent(Base):
    """Обработанный исход саги Inventory.

    Атрибуты:
        event_id: UUID события-исхода (PK).
        processed_at: Время обработки (UTC).
    """

    __tablename__ = "processed_events"

    event_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True
    )
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )
