"""Конфигурация сервиса заказов.

Наследует общий :class:`common.config.BaseAppSettings` и добавляет параметры
заказов: URL PostgreSQL (изолированная БД ``mini_mall_order``), адреса Kafka,
топики команд/исходов Inventory и собственных событий заказа, consumer group,
настройки клиента Catalog (base URL, таймаут HTTP, breaker), лимиты заказа
(число позиций и количество), параметры watchdog «зависших» ``pending``-заказов
и настройки релея outbox.
"""

from common.config import BaseAppSettings


class Settings(BaseAppSettings):
    """Настройки order-сервиса.

    Дополнительно к базовым полям добавляет:
        database_url: URL PostgreSQL (переопределяет базовый — БД заказов
            изолирована, ``mini_mall_order``).
        kafka_bootstrap_servers: Адреса брокеров Kafka (переопределяет базовый).
        inventory_commands_topic: Командный топик Inventory
            (reserve/confirm/release).
        inventory_events_topic: Событийный топик исходов Inventory
            (``inventory.reserved`` и т.п.).
        order_events_topic: Топик событий заказа (``order.created`` и т.п.).
        consumer_group: Consumer group Kafka-потребителя исходов.
        catalog_base_url: База HTTP-клиента Catalog.
        catalog_http_timeout: Таймаут HTTP-вызова Catalog, секунды.
        breaker_failure_threshold: Порог отказов для размыкания breaker.
        breaker_open_seconds: Время открытого состояния breaker, секунды.
        order_max_items: Максимум позиций в одном заказе (сверх — 422).
        item_max_quantity: Максимум количества одной позиции.
        pending_watchdog_max_age: Максимальный возраст ``pending``-заказа без
            исхода резерва, секунды (сверх — watchdog переводит в ``failed``).
        pending_watchdog_interval: Пауза между проходами watchdog, секунды.
        watchdog_batch_size: Максимум заказов за один проход watchdog.
        outbox_batch_size: Размер пачки строк outbox за один проход релея.
        outbox_poll_interval: Пауза релея между проходами, секунды.
        outbox_max_attempts: Максимум попыток обработки строки outbox.
        outbox_backoff_base: База экспоненциальной задержки между попытками.
        outbox_retention_seconds: Срок жизни обработанных строк outbox
            (0 — без чистки).
        kafka_publish_timeout: Таймаут публикации сообщения в Kafka, секунды.
        page_max_limit: Максимум размера страницы списка заказов.
        otel_exporter_otlp_endpoint: Endpoint OTLP для трейсов; пусто —
            tracing выключен.
    """

    app_name: str = "order-service"
    database_url: str = (
        "postgresql+asyncpg://postgres:postgres@localhost:5432/mini_mall_order"
    )
    kafka_bootstrap_servers: str = "localhost:9092"
    inventory_commands_topic: str = "inventory.commands"
    inventory_events_topic: str = "inventory.events"
    order_events_topic: str = "order.events"
    consumer_group: str = "order-service"
    catalog_base_url: str = "http://localhost:8100"
    catalog_http_timeout: float = 5.0
    breaker_failure_threshold: int = 5
    breaker_open_seconds: float = 30.0
    order_max_items: int = 50
    item_max_quantity: int = 100
    pending_watchdog_max_age: int = 1800
    pending_watchdog_interval: float = 30.0
    watchdog_batch_size: int = 100
    outbox_batch_size: int = 100
    outbox_poll_interval: float = 1.0
    outbox_max_attempts: int = 10
    outbox_backoff_base: float = 1.0
    outbox_retention_seconds: int = 86400
    kafka_publish_timeout: float = 5.0
    page_max_limit: int = 100
    otel_exporter_otlp_endpoint: str = ""


settings = Settings()
