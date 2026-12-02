"""Unit-тесты настроек order-сервиса (задача 1.2).

Проверяются: значения по умолчанию (изолированная БД, топики, лимиты,
watchdog, outbox) и переопределение из переменных окружения.
"""

from __future__ import annotations

from app.config import Settings


def test_settings_defaults() -> None:
    """Значения по умолчанию соответствуютdevelopment-конфигурации."""
    s = Settings(_env_file=None)
    assert s.app_name == "order-service"
    assert s.database_url.endswith("mini_mall_order")
    assert s.kafka_bootstrap_servers == "localhost:9092"
    assert s.inventory_commands_topic == "inventory.commands"
    assert s.inventory_events_topic == "inventory.events"
    assert s.order_events_topic == "order.events"
    assert s.consumer_group == "order-service"
    assert s.catalog_base_url == "http://localhost:8100"
    assert s.catalog_http_timeout == 5.0
    assert s.breaker_failure_threshold == 5
    assert s.breaker_open_seconds == 30.0
    assert s.item_max_quantity == 100
    assert s.pending_watchdog_max_age == 1800
    assert s.pending_watchdog_interval == 30.0
    assert s.outbox_batch_size == 100
    assert s.outbox_poll_interval == 1.0
    assert s.outbox_max_attempts == 10
    assert s.outbox_backoff_base == 1.0
    assert s.outbox_retention_seconds == 86400
    assert s.otel_exporter_otlp_endpoint == ""


def test_settings_env_overrides() -> None:
    """Переменные окружения переопределяют поля настроек."""
    s = Settings(
        _env_file=None,
        DATABASE_URL="postgresql+asyncpg://u:p@h:5432/db",
        KAFKA_BOOTSTRAP_SERVERS="broker:29092",
        INVENTORY_COMMANDS_TOPIC="inv.cmd",
        INVENTORY_EVENTS_TOPIC="inv.evt",
        ORDER_EVENTS_TOPIC="ord.evt",
        CONSUMER_GROUP="grp",
        CATALOG_BASE_URL="http://catalog:8000",
        CATALOG_HTTP_TIMEOUT="2.5",
        BREAKER_FAILURE_THRESHOLD="3",
        BREAKER_OPEN_SECONDS="10.0",
        ORDER_MAX_ITEMS="10",
        ITEM_MAX_QUANTITY="7",
        PENDING_WATCHDOG_MAX_AGE="600",
        PENDING_WATCHDOG_INTERVAL="5.0",
        OUTBOX_MAX_ATTEMPTS="4",
        OUTBOX_BACKOFF_BASE="0.5",
        OUTBOX_RETENTION_SECONDS="0",
        PAGE_MAX_LIMIT="50",
    )
    assert s.database_url == "postgresql+asyncpg://u:p@h:5432/db"
    assert s.kafka_bootstrap_servers == "broker:29092"
    assert s.inventory_commands_topic == "inv.cmd"
    assert s.inventory_events_topic == "inv.evt"
    assert s.order_events_topic == "ord.evt"
    assert s.consumer_group == "grp"
    assert s.catalog_base_url == "http://catalog:8000"
    assert s.catalog_http_timeout == 2.5
    assert s.breaker_failure_threshold == 3
    assert s.breaker_open_seconds == 10.0
    assert s.order_max_items == 10
    assert s.item_max_quantity == 7
    assert s.pending_watchdog_max_age == 600
    assert s.pending_watchdog_interval == 5.0
    assert s.outbox_max_attempts == 4
    assert s.outbox_backoff_base == 0.5
    assert s.outbox_retention_seconds == 0
    assert s.page_max_limit == 50
