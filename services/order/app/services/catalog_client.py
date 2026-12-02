"""HTTP-клиент Catalog для валидации продукта и снятия снимков (design D7).

Асинхронный вызов ``GET /api/v1/products/{product_id}`` с явным таймаутом из
настроек и circuit breaker (:mod:`app.services.breaker`). Трассовый контекст
пропагируется на исходящий вызов инструментацией httpx (OpenTelemetry).

Итог валидации:

    - ``200`` и ``is_active`` — :class:`CatalogProduct` со снимком
      ``sku``/``unit_price``/``currency``;
    - ``200`` без ``is_active`` — :class:`CatalogProduct` с ``is_active=False``;
    - ``404`` — ``None`` (продукта нет);
    - таймаут/сеть/5xx/breaker — :class:`app.errors.CatalogUnavailable` (→ 503).
"""

from __future__ import annotations

from decimal import Decimal
from uuid import UUID

import httpx
import structlog
from pydantic import BaseModel

from app.config import settings
from app.errors import CatalogUnavailable
from app.services.breaker import BreakerOpenError, CircuitBreaker, catalog_breaker

logger = structlog.get_logger()


class CatalogProduct(BaseModel):
    """Снимок продукта каталога (только поля, нужные заказу)."""

    product_id: UUID
    sku: str
    unit_price: Decimal
    currency: str
    is_active: bool


class CatalogClient:
    """HTTP-клиент Catalog под защитой breaker."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        breaker: CircuitBreaker | None = None,
    ) -> None:
        self._client = client
        self._breaker = breaker if breaker is not None else catalog_breaker

    async def fetch_product(self, product_id: UUID) -> CatalogProduct | None:
        """Возвращает снимок продукта, ``None`` (404) или ``CatalogUnavailable``.

        Исключения:
            CatalogUnavailable: таймаут, сеть, 5xx или открытый breaker (→ 503).
        """
        try:
            return await self._breaker.call(
                self._fetch, product_id, timeout=settings.catalog_http_timeout
            )
        except BreakerOpenError as exc:
            logger.warning("catalog_breaker_open", product_id=str(product_id))
            raise CatalogUnavailable("catalog is temporarily unavailable") from exc
        except CatalogUnavailable:
            raise
        except Exception as exc:
            logger.warning("catalog_call_failed", error=str(exc))
            raise CatalogUnavailable("catalog is temporarily unavailable") from exc

    async def _fetch(self, product_id: UUID, *, timeout: float) -> CatalogProduct:
        """Сам HTTP-вызов; 404 -> ``None``, неактивный -> ``is_active=False``."""
        try:
            response = await self._client.get(
                f"/api/v1/products/{product_id}", timeout=timeout
            )
        except (TimeoutError, httpx.HTTPError) as exc:
            logger.warning("catalog_http_error", error=str(exc))
            raise CatalogUnavailable("catalog is temporarily unavailable") from exc
        if response.status_code == httpx.codes.NOT_FOUND:
            return None
        if response.is_error:
            logger.warning(
                "catalog_unexpected_status", status_code=response.status_code
            )
            raise CatalogUnavailable("catalog is temporarily unavailable")
        body = response.json()
        return CatalogProduct(
            product_id=product_id,
            sku=body["sku"],
            unit_price=Decimal(str(body["price"])),
            currency=body["currency"],
            is_active=body.get("is_active", False),
        )
