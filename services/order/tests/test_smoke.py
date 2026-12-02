"""Smoke-тест приложения заказов (Testcontainers PG, задача 1.6).

Приложение создаётся, ``/health/live`` отвечает, БД доступна через
переопределённую зависимость.
"""

from __future__ import annotations


async def test_app_serves_health_live(client) -> None:
    response = await client.get("/health/live")
    assert response.status_code == 200
    assert response.json() == {"status": "alive"}


async def test_health_ready_with_real_db(client) -> None:
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


async def test_metrics_scrapeable(client) -> None:
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert b"order_outbox_pending" in response.content
