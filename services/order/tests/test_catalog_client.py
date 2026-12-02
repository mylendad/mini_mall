"""Unit-тесты HTTP-клиента Catalog (задача 3.1).

Проверяются: 200 happy path (снимок sku/price/currency), 404 → ``None``,
неактивный продукт → ``is_active=False``, таймаут на реальном сокете →
``CatalogUnavailable``, breaker открывается после порога подряд идущих
сбоев и fail-fast не трогает сокет.
"""

from __future__ import annotations

import json
import time
import uuid

import httpx
import pytest

from app.config import settings
from app.errors import CatalogUnavailable
from app.services.breaker import CircuitBreaker
from app.services.catalog_client import CatalogClient, CatalogProduct
from tests.stubs import StubCatalogServer, StubResponse

PRODUCT_ID = uuid.uuid4()
_PATH = f"/api/v1/products/{PRODUCT_ID}"


def _product_body(**overrides) -> dict:
    body = {
        "id": str(PRODUCT_ID),
        "sku": "SKU-1",
        "price": "100.50",
        "currency": "RUB",
        "is_active": True,
    }
    body.update(overrides)
    return body


def _stub(**kwargs) -> StubCatalogServer:
    body = json.dumps(_product_body(**kwargs)).encode()
    return StubCatalogServer(lambda path: StubResponse(status=200, body=body))


async def test_happy_path_snapshot() -> None:
    server = _stub()
    await server.start()
    try:
        async with httpx.AsyncClient(base_url=server.base_url) as http:
            client = CatalogClient(http)
            product = await client.fetch_product(PRODUCT_ID)
        assert isinstance(product, CatalogProduct)
        assert product.sku == "SKU-1"
        assert product.unit_price == 100.50
        assert product.currency == "RUB"
        assert product.is_active is True
        assert product.product_id == PRODUCT_ID
        assert server.requests == [_PATH]
    finally:
        await server.stop()


async def test_404_missing_product() -> None:
    server = StubCatalogServer(
        lambda path: StubResponse(status=404, body=b'{"error": {}}')
    )
    await server.start()
    try:
        async with httpx.AsyncClient(base_url=server.base_url) as http:
            client = CatalogClient(http)
            assert await client.fetch_product(PRODUCT_ID) is None
    finally:
        await server.stop()


async def test_inactive_product() -> None:
    server = _stub(is_active=False)
    await server.start()
    try:
        async with httpx.AsyncClient(base_url=server.base_url) as http:
            product = await CatalogClient(http).fetch_product(PRODUCT_ID)
        assert product is not None
        assert product.is_active is False
    finally:
        await server.stop()


async def test_timeout_maps_to_unavailable() -> None:
    """Стаб молчит дольше таймаута -> ``CatalogUnavailable`` быстрее лимита."""
    original = settings.catalog_http_timeout
    server = StubCatalogServer(
        lambda path: StubResponse(status=200, body=b"{}", delay=5.0)
    )
    await server.start()
    try:
        settings.catalog_http_timeout = 0.5
        async with httpx.AsyncClient(base_url=server.base_url) as http:
            client = CatalogClient(http)
            start = time.monotonic()
            with pytest.raises(CatalogUnavailable):
                await client.fetch_product(PRODUCT_ID)
            assert time.monotonic() - start < 3.0
    finally:
        settings.catalog_http_timeout = original
        await server.stop()


async def test_breaker_opens_after_threshold_failures() -> None:
    """Порог подряд сбоев (зависшие ответы) -> открытый breaker -> fail-fast."""
    original = settings.catalog_http_timeout
    server = StubCatalogServer(
        lambda path: StubResponse(status=200, body=b"{}", delay=5.0)
    )
    await server.start()
    try:
        settings.catalog_http_timeout = 0.3
        breaker = CircuitBreaker(failure_threshold=3, open_seconds=30.0)
        async with httpx.AsyncClient(base_url=server.base_url) as http:
            client = CatalogClient(http, breaker=breaker)
            for _ in range(3):
                with pytest.raises(CatalogUnavailable):
                    await client.fetch_product(PRODUCT_ID)
            assert breaker.state == "open"

            calls_before = len(server.requests)
            with pytest.raises(CatalogUnavailable):
                await client.fetch_product(PRODUCT_ID)
            # Открытый breaker: сеть даже не опрашивается (fail-fast).
            assert len(server.requests) == calls_before
    finally:
        settings.catalog_http_timeout = original
        await server.stop()
