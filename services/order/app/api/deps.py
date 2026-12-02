"""Разрешение пользователя из доверенного заголовка шлюза.

API Gateway валидирует JWT и внедряет ``X-User-ID`` (UUID). Сервис проверяет
только наличие и формат заголовка: отсутствующий или не-UUID -> 401
(MISSING_USER_CONTEXT / INVALID_USER_CONTEXT из ``common.errors``).
Собственная аутентификация не реализуется — identity принадлежит шлюзу.
"""

from __future__ import annotations

import uuid
from uuid import UUID

from common.errors import ErrorCode, error_detail
from fastapi import Header, HTTPException


async def get_user_id(
    x_user_id: str | None = Header(default=None, alias="X-User-ID"),
) -> UUID:
    """Возвращает UUID владельца заказа или 401 в стандартном конверте."""
    if not x_user_id:
        raise HTTPException(
            status_code=ErrorCode.MISSING_USER_CONTEXT.status_code,
            detail=error_detail(ErrorCode.MISSING_USER_CONTEXT),
        )
    try:
        return UUID(x_user_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=ErrorCode.INVALID_USER_CONTEXT.status_code,
            detail=error_detail(ErrorCode.INVALID_USER_CONTEXT),
        ) from exc


def correlation_id_from_request(request_id: str | None) -> uuid.UUID | None:
    """Извлекает ``correlation_id`` из ``X-Request-ID`` (если это UUID)."""
    if not request_id:
        return None
    try:
        return UUID(request_id)
    except ValueError:
        return None
