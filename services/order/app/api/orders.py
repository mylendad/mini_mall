"""HTTP-эндпоинты заказов.

Маршруты (под ``/api/v1``): создание (``POST /orders``, поддержка
``Idempotency-Key``), чтение (``GET /orders/{id}``, owner-scoped), список
(``GET /orders``, пагинированный, newest first, только свои), завершение
(``POST /orders/{id}/complete``) и отмена (``POST /orders/{id}/cancel``).
Владелец определяется доверенным заголовком шлюза ``X-User-ID``;
``X-Request-ID`` пропагируется как ``correlation_id`` саги.
"""

from __future__ import annotations

import uuid

import structlog
from common.errors import error_detail
from fastapi import APIRouter, Depends, Header, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import correlation_id_from_request, get_user_id
from app.database import get_db
from app.errors import CatalogUnavailable
from app.schemas.orders import (
    EmptyBody,
    OrderCreate,
    OrderListResponse,
    OrderResponse,
)
from app.services.catalog_client import CatalogClient
from app.services.catalog_http import get_catalog_http_client
from app.services.orders import OrderService, order_total

router = APIRouter(prefix="/api/v1/orders", tags=["orders"])

logger = structlog.get_logger()


async def get_catalog_client() -> CatalogClient:
    """FastAPI-зависимость: клиент Catalog на модульном httpx-клиенте."""
    return CatalogClient(get_catalog_http_client())


def _bind_correlation(request_id: str | None) -> uuid.UUID | None:
    """Привязывает ``correlation_id`` к контексту логов и возвращает его."""
    correlation_id = correlation_id_from_request(request_id)
    if correlation_id:
        structlog.contextvars.bind_contextvars(correlation_id=str(correlation_id))
    return correlation_id


def _catalog_unavailable(exc: CatalogUnavailable) -> HTTPException:
    """503 в стандартном конверте (без утечки внутренностей)."""
    detail = exc.detail()
    return HTTPException(
        status_code=503,
        detail=error_detail(detail["code"], detail["message"]),
    )


@router.post("", response_model=OrderResponse, status_code=201)
async def create_order(
    payload: OrderCreate,
    db: AsyncSession = Depends(get_db),
    catalog: CatalogClient = Depends(get_catalog_client),
    user_id: uuid.UUID = Depends(get_user_id),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
) -> OrderResponse:
    """Создаёт заказ (``201``): валидация Catalog → снимки → команда reserve.

    Исключения:
        404: продукт каталога не найден; 422: продукт неактивен;
        503: Catalog недоступен (или breaker открыт) — заказ не создаётся.
    """
    correlation_id = _bind_correlation(x_request_id)
    try:
        order = await OrderService(db, catalog).create(
            user_id=user_id,
            payload=payload,
            idempotency_key=idempotency_key,
            correlation_id=correlation_id,
        )
    except CatalogUnavailable as exc:
        raise _catalog_unavailable(exc) from exc
    response = OrderResponse.model_validate(order)
    logger.info(
        "order.created",
        order_id=str(order.id),
        total=str(order_total(order)),
    )
    return response


@router.get("", response_model=OrderListResponse)
async def list_orders(
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_user_id),
    limit: int = Query(default=20, ge=1),
    offset: int = Query(default=0, ge=0),
) -> OrderListResponse:
    """Список заказов вызывающего (newest first, пагинация)."""
    orders, total = await OrderService(db, None).list(
        user_id, limit=limit, offset=offset
    )
    return OrderListResponse(
        total=total,
        limit=limit,
        offset=offset,
        items=[OrderResponse.model_validate(o) for o in orders],
    )


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_user_id),
) -> OrderResponse:
    """Возвращает заказ владельца (``200``) или ``404 ORDER_NOT_FOUND``.

    Чужой заказ неотличим от несуществующего (owner isolation).
    """
    order = await OrderService(db, None).get(order_id, user_id)
    return OrderResponse.model_validate(order)


@router.post("/{order_id}/complete", response_model=OrderResponse)
async def complete_order(
    order_id: uuid.UUID,
    _body: EmptyBody,
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_user_id),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
) -> OrderResponse:
    """Завершение (``reserved`` → ``completing`` + команда confirm; 409/404)."""
    correlation_id = _bind_correlation(x_request_id)
    order = await OrderService(db, None).complete(
        order_id, user_id=user_id, correlation_id=correlation_id
    )
    return OrderResponse.model_validate(order)


@router.post("/{order_id}/cancel", response_model=OrderResponse)
async def cancel_order(
    order_id: uuid.UUID,
    _body: EmptyBody,
    db: AsyncSession = Depends(get_db),
    user_id: uuid.UUID = Depends(get_user_id),
    x_request_id: str | None = Header(default=None, alias="X-Request-ID"),
) -> OrderResponse:
    """Отмена (``reserved`` → ``cancelling`` + команда release; 409/404)."""
    correlation_id = _bind_correlation(x_request_id)
    order = await OrderService(db, None).cancel(
        order_id, user_id=user_id, correlation_id=correlation_id
    )
    return OrderResponse.model_validate(order)
