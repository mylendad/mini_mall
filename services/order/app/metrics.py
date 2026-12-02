"""Prometheus-счётчики, специфичные для заказов.

Общие (request'ы, latency, request_id) предоставляет
``common.middleware.PrometheusMetricsMiddleware``; здесь — счётчики бизнес-
метрик (создание/завершение/отмена/неудача заказов), команд и исходов саги,
релея outbox и задания-сторожа. Регистрация в ``prometheus_client`` глобальная,
поэтому коллизий между сервисами в одном процессе не бывает.
"""

from prometheus_client import Counter, Gauge

#: Заказы по созданным/завершённым/отменённым/неудачным переходам.
orders_created_total = Counter(
    "orders_created_total",
    "Total number of orders created",
)

orders_completed_total = Counter(
    "orders_completed_total",
    "Total number of orders completed",
)

orders_cancelled_total = Counter(
    "orders_cancelled_total",
    "Total number of orders cancelled",
)

orders_failed_total = Counter(
    "orders_failed_total",
    "Total number of orders failed",
    ["reason"],
)

#: Команды саги, поставленные в outbox (по типу команды).
saga_commands_published_total = Counter(
    "saga_commands_published_total",
    "Total number of saga commands written to the outbox",
    ["command"],
)

#: Исходы саги, обработанные потребителем (по типу события).
saga_outcomes_consumed_total = Counter(
    "saga_outcomes_consumed_total",
    "Total number of saga outcomes consumed",
    ["event_type"],
)

#: Строки outbox в состоянии ``pending`` (наблюдение за отставанием релея).
outbox_pending = Gauge(
    "order_outbox_pending",
    "Number of pending outbox rows",
)

#: Строки outbox, исчерпавшие попытки публикации.
outbox_failures_total = Counter(
    "order_outbox_failures_total",
    "Total number of outbox rows that exhausted their publish attempts",
)

#: Проходы задания-сторожа и обработанные им заказы.
watchdog_runs_total = Counter(
    "order_watchdog_runs_total",
    "Total number of pending-order watchdog runs",
)

watchdog_processed_total = Counter(
    "order_watchdog_processed_total",
    "Total number of stale pending orders failed by the watchdog",
)
