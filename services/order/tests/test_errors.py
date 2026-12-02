"""Unit-тесты ошибок order-сервиса (задача 1.3).

Проверяются пары «код ↔ статус ↔ сообщение» для ошибок заказа из общего
каталога и локального кода недоступности Catalog.
"""

from __future__ import annotations

from http import HTTPStatus

from common.errors import ErrorCode

from app.errors import CATALOG_UNAVAILABLE, CatalogUnavailable


def test_order_codes_registered_in_shared_catalog() -> None:
    """Коды заказов зарегистрированы в общем каталоге с фиксированными статусами."""
    assert ErrorCode.ORDER_NOT_FOUND.status_code == HTTPStatus.NOT_FOUND
    assert ErrorCode.ORDER_NOT_FOUND.value == "ORDER_NOT_FOUND"
    assert ErrorCode.ORDER_NOT_FOUND.message == "Order not found"

    assert ErrorCode.INVALID_ORDER_STATE.status_code == HTTPStatus.CONFLICT
    assert ErrorCode.INVALID_ORDER_STATE.value == "INVALID_ORDER_STATE"
    assert ErrorCode.INVALID_ORDER_STATE.message


def test_shared_user_context_codes_reused() -> None:
    """Заголовок пользователя проверяется общими кодами (identity — у шлюза)."""
    assert ErrorCode.MISSING_USER_CONTEXT.status_code == HTTPStatus.UNAUTHORIZED
    assert ErrorCode.INVALID_USER_CONTEXT.status_code == HTTPStatus.UNAUTHORIZED


def test_catalog_unavailable_mapping() -> None:
    """Недоступность Catalog -> локальный код 503 в стандартном конверте."""
    exc = CatalogUnavailable()
    detail = exc.detail()
    assert detail["code"] == CATALOG_UNAVAILABLE == "CATALOG_UNAVAILABLE"
    assert detail["message"] == "Catalog is temporarily unavailable"
    assert detail["details"] is None
