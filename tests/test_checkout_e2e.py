"""Кросс-сервисный checkout-сценарий платформы (задача 8.3).

Order-service и inventory-service запускаются как настоящие подпроцессы
(uvicorn) против Testcontainers PostgreSQL (две изолированные БД) и Kafka;
Catalog — управляемый стаб (задокументированное исключение границы).

Сценарии:
    happy path:    создать заказ → резерв → complete → inventory подтверждает
                   (on_hand списан) → заказ completed;
    компенсация:   создать заказ → резерв → cancel → inventory освобождает
                   (reserved возвращён) → заказ cancelled.

Correlation_id из ``X-Request-ID`` создающего запроса проверяется в событии
``inventory.reserved`` (сквозная корреляция между сервисами).
"""

from __future__ import annotations

import os
import socket
import subprocess
import tempfile
import time
import uuid
from pathlib import Path

import pytest


def _log_file(name: str):
    return tempfile.NamedTemporaryFile(
        prefix=f"e2e_{name}_", suffix=".log", delete=False, mode="w"
    )

REPO_ROOT = Path(__file__).resolve().parents[1]
ALEMBIC_BIN = os.environ.get("ALEMBIC_BIN", str(REPO_ROOT / ".venv/bin/alembic"))
PYTHON = str(REPO_ROOT / ".venv/bin/python")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_http(url: str, timeout: float = 60.0) -> None:
    import httpx

    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=2.0)
            if response.status_code == 200:
                return
        except httpx.HTTPError as exc:
            last = exc
        time.sleep(0.5)
    raise RuntimeError(f"{url} not healthy: {last}")


@pytest.fixture(scope="module")
def postgres_url():
    """Testcontainers PostgreSQL с двумя изолированными БД."""
    from testcontainers.postgres import PostgresContainer

    with PostgresContainer(
        "postgres:16-alpine", username="test", password="test", dbname="test"
    ) as postgres:
        host = postgres.get_container_host_ip()
        port = postgres.get_exposed_port(5432)
        base = f"postgresql+asyncpg://test:test@{host}:{port}"
        # Две БД: инвентарь и заказы (database-per-service).
        for db in ("inventory", "orders"):
            result = postgres.exec(
                f"psql -U test -d test -c 'CREATE DATABASE test_{db}'"
            )
            assert result.exit_code == 0, result.output
        yield {"inventory": f"{base}/test_inventory", "orders": f"{base}/test_orders"}


@pytest.fixture(scope="module")
def kafka_server():
    from testcontainers.kafka import KafkaContainer

    with KafkaContainer("confluentinc/cp-kafka:7.6.0") as kafka:
        yield kafka.get_bootstrap_server()


@pytest.fixture(scope="module")
def catalog_port():
    """Стаб Catalog на свободном порту (подпроцесс)."""
    port = _free_port()
    proc = subprocess.Popen(
        [PYTHON, str(REPO_ROOT / "tests" / "catalog_stub_server.py"), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _wait_http(f"http://127.0.0.1:{port}/api/v1/products/6f1a1f0e-6c5e-4d61-9f5b-3f0f4e2a7b11")
    yield port
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture(scope="module")
def services(postgres_url, kafka_server, catalog_port):
    """Миграции + подпроцессы inventory-service и order-service."""

    inventory_port = _free_port()
    order_port = _free_port()
    procs: list[subprocess.Popen] = []
    try:
        # Миграции обеих БД.
        for service_dir, url in (
            ("services/inventory", postgres_url["inventory"]),
            ("services/order", postgres_url["orders"]),
        ):
            result = subprocess.run(
                [ALEMBIC_BIN, "-c", "alembic.ini", "upgrade", "head"],
                cwd=str(REPO_ROOT / service_dir),
                env={**os.environ, "DATABASE_URL": url},
                capture_output=True,
                text=True,
                check=False,
            )
            assert result.returncode == 0, (
                f"migrate {service_dir} failed:\n{result.stdout}\n{result.stderr}"
            )

        common_env = {
            **os.environ,
            "KAFKA_BOOTSTRAP_SERVERS": kafka_server,
            "LOG_LEVEL": "INFO",
            "PYTHONUNBUFFERED": "1",
        }
        procs.append(
            subprocess.Popen(
                [
                    PYTHON,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(inventory_port),
                ],
                cwd=str(REPO_ROOT / "services/inventory"),
                env={
                    **common_env,
                    "DATABASE_URL": postgres_url["inventory"],
                    "APP_NAME": "inventory-service",
                },
                stdout=_log_file("inventory.out"),
                stderr=subprocess.STDOUT,
            )
        )
        procs.append(
            subprocess.Popen(
                [
                    PYTHON,
                    "-m",
                    "uvicorn",
                    "app.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(order_port),
                ],
                cwd=str(REPO_ROOT / "services/order"),
                env={
                    **common_env,
                    "DATABASE_URL": postgres_url["orders"],
                    "CATALOG_BASE_URL": f"http://127.0.0.1:{catalog_port}",
                    "APP_NAME": "order-service",
                },
                stdout=_log_file("order.out"),
                stderr=subprocess.STDOUT,
            )
        )
        _wait_http(f"http://127.0.0.1:{inventory_port}/health/ready")
        _wait_http(f"http://127.0.0.1:{order_port}/health/ready")
        yield {
            "inventory": f"http://127.0.0.1:{inventory_port}",
            "order": f"http://127.0.0.1:{order_port}",
        }
    finally:
        for proc in procs:
            proc.terminate()
        for proc in procs:
            proc.wait(timeout=15)


def _wait_order_status(base: str, order_id: str, status: str, timeout: float = 90.0) -> dict:
    import httpx

    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = httpx.get(
            f"{base}/api/v1/orders/{order_id}", headers={"X-User-ID": str(_USER)}, timeout=5.0
        )
        assert response.status_code == 200, response.text
        last = response.json()
        if last["status"] == status:
            return last
        time.sleep(0.5)
    raise AssertionError(f"order never reached {status}: {last}")


def _wait_stock(base: str, item_id: str, field: str, value: int, timeout: float = 90.0) -> dict:
    import httpx

    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        response = httpx.get(f"{base}/stock-items/{item_id}", timeout=5.0)
        assert response.status_code == 200, response.text
        last = response.json()
        if last[field] == value:
            return last
        time.sleep(0.5)
    raise AssertionError(f"stock {field} never reached {value}: {last}")


_USER = uuid.uuid4()


def _create_order(base: str, product_id: str) -> tuple[str, str]:
    import httpx

    request_id = str(uuid.uuid4())
    response = httpx.post(
        f"{base}/api/v1/orders",
        json={
            "items": [
                {
                    "product_id": product_id,
                    "quantity": 1,
                }
            ]
        },
        headers={"X-User-ID": str(_USER), "X-Request-ID": request_id},
        timeout=15.0,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"], request_id


def _create_stock(base: str, sku: str, on_hand: int) -> str:
    import httpx

    response = httpx.post(
        f"{base}/stock-items",
        json={"sku": sku, "quantity_on_hand": on_hand},
        timeout=15.0,
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_end_to_end_reserve_and_confirm(services, kafka_server) -> None:
    """Happy path: создать → reserved → complete → inventory подтверждает."""
    import httpx

    inventory_base, order_base = services["inventory"], services["order"]
    stock_item_id = _create_stock(inventory_base, "E2E-SKU", 10)
    order_id, request_id = _create_order(
        order_base, "6f1a1f0e-6c5e-4d61-9f5b-3f0f4e2a7b11"
    )

    # Резерв: заказ reserved, зарезервированное количество появилось.
    order = _wait_order_status(order_base, order_id, "reserved")
    assert order["items"][0]["sku"] == "E2E-SKU"
    stock = _wait_stock(inventory_base, stock_item_id, "quantity_reserved", 1)
    assert stock["quantity_on_hand"] == 10
    assert stock["available"] == 9

    # Сквозная корреляция: inventory.reserved несёт X-Request-ID создания.
    correlation = _consume_event_correlation(kafka_server, "inventory.events")
    assert correlation == request_id

    # Complete → inventory подтверждает → заказ completed, stock списан.
    response = httpx.post(
        f"{order_base}/api/v1/orders/{order_id}/complete",
        json={},
        headers={"X-User-ID": str(_USER), "X-Request-ID": request_id},
        timeout=15.0,
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "completing"
    order = _wait_order_status(order_base, order_id, "completed")
    stock = _wait_stock(
        inventory_base, stock_item_id, "quantity_on_hand", 9
    )
    assert stock["quantity_reserved"] == 0  # подтвердил: списано из on_hand


def test_end_to_end_compensation(services) -> None:
    """Компенсация: создать → reserved → cancel → stock освобождён."""
    import httpx

    inventory_base, order_base = services["inventory"], services["order"]
    stock_item_id = _create_stock(inventory_base, "E2E-SKU-2", 5)
    order_id, request_id = _create_order(
        order_base, "7a2b2f1e-6c5e-4d61-9f5b-4a1f5e3b8c22"
    )

    _wait_order_status(order_base, order_id, "reserved")
    _wait_stock(inventory_base, stock_item_id, "quantity_reserved", 1)

    response = httpx.post(
        f"{order_base}/api/v1/orders/{order_id}/cancel",
        json={},
        headers={"X-User-ID": str(_USER), "X-Request-ID": request_id},
        timeout=15.0,
    )
    assert response.status_code == 200, response.text
    _wait_order_status(order_base, order_id, "cancelled")
    # Компенсация: резерва больше нет, available восстановлен.
    stock = _wait_stock(inventory_base, stock_item_id, "quantity_reserved", 0)
    assert stock["available"] == 5


def _consume_event_correlation(kafka_server: str, topic: str) -> str:
    """Читает события топика и возвращает correlation_id последнего исхода."""
    import asyncio
    import json as jsonlib

    from aiokafka import AIOKafkaConsumer

    async def _read() -> list[dict]:
        consumer = AIOKafkaConsumer(
            topic,
            bootstrap_servers=kafka_server,
            group_id=f"e2e-{uuid.uuid4()}",
            auto_offset_reset="earliest",
            value_deserializer=lambda v: jsonlib.loads(v.decode("utf-8")),
        )
        await asyncio.wait_for(consumer.start(), 20.0)
        try:
            messages = []
            while True:
                try:
                    msg = await asyncio.wait_for(consumer.getone(), timeout=2.0)
                except TimeoutError:
                    break
                if msg is None:
                    break
                messages.append(msg.value)
            return messages
        finally:
            await asyncio.wait_for(consumer.stop(), 10.0)

    events = asyncio.run(_read())
    reserved = [e for e in events if e["event_type"] == "inventory.reserved"]
    assert reserved, f"no inventory.reserved events in {topic}"
    return str(reserved[-1]["correlation_id"])
