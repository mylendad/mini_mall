"""Интеграционные тесты API заказов (Testcontainers PG, задача 3.4).

Проверяются: отсутствующий/не-UUID ``X-User-ID`` → 401 конверт, создание
201, owner-scoped 404 (чужой = несуществующий), список только своих
заказов newest first. Catalog-зависимость перекрыта стабом.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest

from app.api.orders import get_catalog_client
from app.main import app
from app.services.catalog_client import CatalogClient, CatalogProduct

USER_A = uuid.uuid4()
USER_B = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean(clean_db):
    yield

@pytest.fixture(autouse=True)
def _stub_catalog():
    """Перекрывает Catalog-зависимость на каждый тест (client чистит overrides)."""
    app.dependency_overrides[get_catalog_client] = _StubCatalog
    yield
    app.dependency_overrides.pop(get_catalog_client, None)



class _StubCatalog(CatalogClient):
    """Каталог-заглушка: активный продукт с фиксированным снимком."""

    def __init__(self):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku="SKU-API",
            unit_price=Decimal("10.00"),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


async def _create_via_api(client, user_id: uuid.UUID, quantity: int = 1) -> dict:
    response = await client.post(
        "/api/v1/orders",
        json={
            "items": [
                {
                    "product_id": str(_StubCatalog().product.product_id),
                    "quantity": quantity,
                }
            ]
        },
        headers={"X-User-ID": str(user_id), "X-Request-ID": str(uuid.uuid4())},
    )
    assert response.status_code == 201, response.text
    return response.json()


async def test_create_201_snapshots_and_total(client, clean_db) -> None:
    body = await _create_via_api(client, USER_A, quantity=3)
    assert body["status"] == "pending"
    assert body["total"] == "30.00"
    assert body["items"][0]["sku"] == "SKU-API"
    assert body["items"][0]["unit_price"] == "10.00"
    assert "saga_ref" not in body  # внутреннее поле саги не в контракте API


async def test_missing_user_header_401(client, clean_db) -> None:
    response = await client.post(
        "/api/v1/orders",
        json={"items": [{"product_id": str(uuid.uuid4()), "quantity": 1}]},
    )
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "MISSING_USER_CONTEXT"
    assert "request_id" in body


async def test_invalid_user_header_401(client, clean_db) -> None:
    response = await client.get(
        "/api/v1/orders", headers={"X-User-ID": "not-a-uuid"}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_USER_CONTEXT"


async def test_foreign_order_404_identical_to_unknown(client, clean_db) -> None:
    body = await _create_via_api(client, USER_A)
    unknown = await client.get(
        f"/api/v1/orders/{uuid.uuid4()}", headers={"X-User-ID": str(USER_B)}
    )
    foreign = await client.get(
        f"/api/v1/orders/{body['id']}", headers={"X-User-ID": str(USER_B)}
    )
    assert unknown.status_code == foreign.status_code == 404
    assert unknown.json()["error"]["code"] == "ORDER_NOT_FOUND"
    assert foreign.json()["error"]["code"] == "ORDER_NOT_FOUND"
    # Чужие данные не утекают: payloads идентичны по коду и сообщению.
    assert foreign.json()["error"] == unknown.json()["error"]


async def test_owner_can_read_own_order(client, clean_db) -> None:
    body = await _create_via_api(client, USER_A)
    response = await client.get(
        f"/api/v1/orders/{body['id']}", headers={"X-User-ID": str(USER_A)}
    )
    assert response.status_code == 200
    assert response.json()["id"] == body["id"]


async def test_list_returns_only_callers_newest_first(client, clean_db) -> None:
    first = await _create_via_api(client, USER_A)
    second = await _create_via_api(client, USER_A)
    await _create_via_api(client, USER_B)

    response = await client.get(
        "/api/v1/orders", headers={"X-User-ID": str(USER_A)}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["total"] == 2
    assert [o["id"] for o in body["items"]] == [second["id"], first["id"]]

    # Пагинация.
    page = await client.get(
        "/api/v1/orders?limit=1&offset=1", headers={"X-User-ID": str(USER_A)}
    )
    assert [o["id"] for o in page.json()["items"]] == [first["id"]]


async def test_validation_error_envelope(client, clean_db) -> None:
    response = await client.post(
        "/api/v1/orders",
        json={"items": []},
        headers={"X-User-ID": str(USER_A)},
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "request_id" in body


# Перекрытие Catalog-зависимости для всех тестов этого модуля.
app.dependency_overrides[get_catalog_client] = _StubCatalog
