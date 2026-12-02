# Сервис заказов (`services/order`)

Автономный микросервис заказов и Saga Orchestrator платформы: заказы с
позициями (снимки sku/цены на момент размещения), создание с валидацией
против Catalog, оркестрация checkout-саги с Inventory (reserve / confirm /
компенсирующий release), идемпотентные и crash-safe переходы состояний,
публикация команд и событий через outbox-паттерн в Kafka.

База данных PostgreSQL (`mini_mall_order`) — единственный источник истины;
Kafka — единственный канал межсервисной интеграции. Redis и Elasticsearch
не используются. Идентификация владельца — доверенный заголовок шлюза
`X-User-ID` (UUID); собственная аутентификация не реализуется.

## Структура

```text
services/order/
├── pyproject.toml              # зависимости, pytest-asyncio (auto), per-file B008
├── Dockerfile                  # multi-stage из корня репо
├── .env.example                # документация переменных окружения
├── alembic.ini                 # prepend_sys_path = .
├── alembic/
│   ├── env.py                  # async-движок, URL из settings.database_url
│   └── versions/
│       ├── 0001_orders.py          # orders + order_items
│       └── 0002_outbox_saga.py     # order_outbox + processed_events
├── app/
│   ├── main.py                 # create_app, lifespan (relay, consumer, watchdog, catalog-http)
│   ├── config.py               # Settings(BaseAppSettings): DB, Kafka, Catalog, лимиты, outbox
│   ├── database.py             # async engine, async_session_maker, Base, get_db
│   ├── kafka.py                # AIOKafkaProducer, publish_envelope / publish_value
│   ├── metrics.py              # бизнес-счётчики заказов, саги, outbox, watchdog
│   ├── errors.py               # локальный CATALOG_UNAVAILABLE (→ 503)
│   ├── api/
│   │   ├── orders.py           # /api/v1/orders (+complete/cancel, Idempotency-Key)
│   │   └── deps.py             # get_user_id (X-User-ID), correlation из X-Request-ID
│   ├── schemas/
│   │   └── orders.py           # Pydantic-схемы (total — производное поле)
│   ├── models/
│   │   ├── orders.py           # Order, OrderItem (CHECK-домен статусов)
│   │   ├── outbox.py           # OrderOutbox: topic-колонка, envelope JSONB
│   │   └── saga.py             # ProcessedEvent (идемпотентность потребителя)
│   ├── repositories/
│   │   └── order_repo.py       # create/get/list + охраняемый conditional UPDATE
│   └── services/
│       ├── orders.py           # жизненный цикл заказов + команды саги
│       ├── catalog_client.py   # httpx + timeout + breaker + OTel-пропагация
│       ├── catalog_http.py     # жизненный цикл httpx-клиента
│       ├── events.py           # конверты команд/событий, enqueue_event (topic)
│       ├── saga.py             # обработчик исходов Inventory (идемпотентность)
│       ├── watchdog.py         # сторож зависших pending-заказов (SKIP LOCKED)
│       ├── relay.py            # outbox → Kafka (батчи, backoff, ретенция, breaker)
│       ├── consumer.py         # aiokafka-потребитель исходов (ручной commit)
│       └── breaker.py          # CircuitBreaker + catalog_breaker + relay_breaker
└── tests/                      # unit + Testcontainers (PostgreSQL, Kafka)
```

## Конфигурация

| Переменная | По умолчанию | Описание |
|---|---|---|
| `DATABASE_URL` | `postgresql+asyncpg://postgres:postgres@localhost:5432/mini_mall_order` | Асинхронный URL PostgreSQL |
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | Адреса брокеров Kafka |
| `INVENTORY_COMMANDS_TOPIC` | `inventory.commands` | Командный топик саги (reserve/confirm/release) |
| `INVENTORY_EVENTS_TOPIC` | `inventory.events` | Событийный топик исходов Inventory |
| `ORDER_EVENTS_TOPIC` | `order.events` | Топик событий заказа (order.created/…) |
| `CONSUMER_GROUP` | `order-service` | Consumer group потребителя исходов |
| `CATALOG_BASE_URL` | `http://localhost:8100` | База HTTP-клиента Catalog |
| `CATALOG_HTTP_TIMEOUT` | `5.0` | Таймаут HTTP-вызова Catalog (сек) |
| `BREAKER_FAILURE_THRESHOLD` | `5` | Порог подряд идущих отказов для breaker'ов |
| `BREAKER_OPEN_SECONDS` | `30.0` | Время открытого состояния breaker (сек) |
| `ORDER_MAX_ITEMS` | `50` | Максимум позиций в заказе (сверх — 422) |
| `ITEM_MAX_QUANTITY` | `100` | Максимум количества одной позиции (1..100) |
| `PENDING_WATCHDOG_MAX_AGE` | `1800` | Макс. возраст pending-заказа без исхода (сек) |
| `PENDING_WATCHDOG_INTERVAL` | `30.0` | Пауза между проходами сторожа (сек) |
| `WATCHDOG_BATCH_SIZE` | `100` | Максимум заказов за проход сторожа |
| `OUTBOX_POLL_INTERVAL` | `1.0` | Интервал сканирования outbox (сек) |
| `OUTBOX_MAX_ATTEMPTS` | `10` | Макс. число попыток публикации (строка остаётся observable) |
| `OUTBOX_BACKOFF_BASE` | `1.0` | База экспоненциальной задержки (сек) |
| `OUTBOX_RETENTION_SECONDS` | `86400` | Срок жизни обработанных строк outbox; `0` — без чистки |
| `KAFKA_PUBLISH_TIMEOUT` | `5.0` | Таймаут публикации в Kafka (сек) |
| `PAGE_MAX_LIMIT` | `100` | Максимум размера страницы списка заказов |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | *(пусто)* | OTLP/HTTP endpoint трейсов (Jaeger); пусто — tracing выключен |

## База данных

### `orders`

| Поле | Тип | Свойства |
|---|---|---|
| `id` | UUID | PK (он же `saga_ref`) |
| `user_id` | UUID | indexed, владелец из заголовка шлюза |
| `status` | VARCHAR(16) | `pending`/`reserved`/`completing`/`cancelling`/`completed`/`cancelled`/`failed` (CHECK-домен) |
| `idempotency_key` | VARCHAR(255) | nullable, UNIQUE (идемпотентность создания) |
| `currency` | VARCHAR(3) | ISO-4217 |
| `failure_reason` | VARCHAR(255) | nullable, причина перевода в `failed` |
| `saga_ref` | VARCHAR(255) | ссылка на экземпляр саги (= id заказа) |
| `created_at` / `updated_at` | TIMESTAMP(tz) | UTC |

Сумма заказа — производная (`SUM(quantity * unit_price)`), никогда не
хранится (то же правило, что и `available` инвентаря).

### `order_items`

| Поле | Тип | Свойства |
|---|---|---|
| `id` | UUID | PK |
| `order_id` | UUID | FK → `orders.id` ON DELETE RESTRICT, indexed |
| `product_id` | UUID | продукт каталога на момент заказа |
| `sku` | VARCHAR(64) | снимок артикула (мост к SKU-контракту Inventory) |
| `quantity` | INTEGER | CHECK `> 0` |
| `unit_price` | NUMERIC(12,2) | снимок цены, CHECK `> 0` |

### `order_outbox`

| Поле | Тип | Свойства |
|---|---|---|
| `id` | BIGSERIAL | PK |
| `event_id` | UUID | UNIQUE |
| `topic` | VARCHAR(64) | назначение: `inventory.commands` / `order.events` |
| `envelope` | JSONB | конверт `common.events.EventEnvelope` |
| `status` | VARCHAR(32) | `pending` → `processed` |
| `attempt_count` | INTEGER | начальное 0 |
| `last_error` | TEXT | nullable, до 500 символов |
| `created_at` / `processed_at` | TIMESTAMP(tz) | |

### `processed_events`

| Поле | Тип | Свойства |
|---|---|---|
| `event_id` | UUID | PK — идемпотентность потребителя исходов |
| `processed_at` | TIMESTAMP(tz) | UTC |

### Миграции

```bash
cd services/order
DATABASE_URL="postgresql+asyncpg://user:pass@localhost:5432/mini_mall_order" \
  ../../.venv/bin/alembic upgrade head
```

Приложение не создаёт и не изменяет схему на старте — только миграции Alembic.

## API (`/api/v1/orders`)

Владелец всех заказов определяется доверенным заголовком `X-User-ID`
(отсутствует/не-UUID → 401 `MISSING_USER_CONTEXT`/`INVALID_USER_CONTEXT`).
`X-Request-ID` (UUID) пропагируется как `correlation_id` саги.

| Метод | Описание |
|---|---|
| `POST /orders` | Создать `{items: [{product_id, quantity}], currency?}`; 201 pending. Заголовок `Idempotency-Key` сохраняется: повтор возвращает исходный заказ с текущим состоянием. 404 `PRODUCT_NOT_FOUND` (продукта нет), 422 (неактивен / дубликат product_id / границы количества), 503 `CATALOG_UNAVAILABLE` (Catalog недоступен или breaker открыт) — во всех случаях заказ не создаётся |
| `GET /orders` | Список только своих заказов (newest first, `?offset=`, `?limit=`) |
| `GET /orders/{id}` | Свои заказы; 404 `ORDER_NOT_FOUND` (чужой = несуществующий) |
| `POST /orders/{id}/complete` | Только из `reserved` → `completing` + команда `confirm`; 409 `INVALID_ORDER_STATE`, 404 |
| `POST /orders/{id}/cancel` | Только из `reserved` → `cancelling` + команда `release`; 409 `INVALID_ORDER_STATE`, 404 |

Терминальные статусы (`completed`/`cancelled`/`failed`) наступают только по
исходам Inventory, никогда по API-запросу.

## Машина состояний саги

```text
pending    ──inventory.reserved────────────▶  reserved
pending    ──inventory.reservation_failed──▶  failed (компенсация не нужна)
pending    ──watchdog timeout─────────────▶  failed + release-команда
reserved   ──POST /complete───────────────▶  completing (команда confirm)
reserved   ──POST /cancel─────────────────▶  cancelling (команда release)
reserved   ──inventory.reservation.expired▶  failed (склад уже возвращён)
completing ──inventory.confirmed──────────▶  completed
completing ──inventory.reservation.expired▶  failed (поздний confirm — no-op)
cancelling ──inventory.released───────────▶  cancelled
```

Каждый переход — один охраняемый UPDATE:

```sql
UPDATE orders SET status = :to, failure_reason = :reason
WHERE id = :id AND status = :expected
RETURNING id;
```

Ноль совпавших строк: API → 409 `INVALID_ORDER_STATE`; потребитель исходов →
устаревший no-op (исход записан в `processed_events`, состояние не меняется).

## Контракт с Inventory

Команды публикуются в `inventory.commands`; **на проводе — плоский payload
команды** (контракт `inventory-service`, его потребитель валидирует его как
`SagaCommand`):

```json
{
  "event_id": "<uuid>",
  "command": "reserve|confirm|release",
  "order_id": "<uuid>",
  "items": [{"sku": "E2E-SKU", "quantity": 2}],
  "saga_ref": "<order id>",
  "correlation_id": "<uuid>"
}
```

Исходы читаются из `inventory.events` (конверты `EventEnvelope`):
`inventory.reserved`, `inventory.reservation_failed`, `inventory.confirmed`,
`inventory.released`, `inventory.reservation.expired`. Идемпотентность
обработки — по `event_id` (PK в `processed_events`).

## Outbox и релей

1. Каждое изменение состояния с внешним сообщением (заказ + `reserve`
   команда + `order.created`, переход + событие заказа, команда
   confirm/release) пишет `EventEnvelope` в `order_outbox` в той же
   транзакции. Назначение задаёт колонка `topic` (один outbox, два топика).
2. Фоновый релей публикует пачку `pending`-строк в топики строк: команды
   саги — плоским payload'ом в `inventory.commands`, события заказа —
   конвертами в `order.events` (ключ = `event_id`), под защитой
   `relay_breaker`.
3. Задержка между попытками — экспоненциальная (`base * 2**(attempt-1)`);
   после `OUTBOX_MAX_ATTEMPTS` строка остаётся `pending` с `last_error`
   (observable, не блокирует очередь).
4. Обработанные строки чистятся по ретенции `OUTBOX_RETENTION_SECONDS`.

Недоступность Kafka никогда не ломает синхронный путь: создание и отмены
работают, сообщения накапливаются и публикуются после восстановления.

## Истечение и сторож

- `inventory.reservation.expired` для `reserved`/`completing` заказа →
  `failed` с причиной (компенсация не нужна — склад уже возвращён
  инвентарём); последующий confirm/release — записанный no-op.
- Задание-сторож (интервал `PENDING_WATCHDOG_INTERVAL`) выбирает
  `pending`-заказы старше `PENDING_WATCHDOG_MAX_AGE` `FOR UPDATE SKIP
  LOCKED`, переводит их в `failed` с таймаут-причиной и пишет компенсирующую
  команду `release` той же транзакцией. Release истёкшего/несуществующего
  резерва — идемпотентный успех инвентаря.

## Метрики

Помимо общих HTTP-метрик (`common.middleware`) сервис экспортирует:

| Метрика | Тип | Описание |
|---|---|---|
| `orders_created_total` | Counter | созданные заказы |
| `orders_completed_total` | Counter | заказы, завершённые исходом confirm |
| `orders_cancelled_total` | Counter | заказы, отменённые исходом released |
| `orders_failed_total{reason}` | Counter | неудачные заказы (причина — лейбл) |
| `saga_commands_published_total{command}` | Counter | команды саги в outbox |
| `saga_outcomes_consumed_total{event_type}` | Counter | обработанные исходы |
| `order_outbox_pending` | Gauge | отставание релея |
| `order_outbox_failures_total` | Counter | строки, исчерпавшие попытки |
| `order_watchdog_runs_total` / `order_watchdog_processed_total` | Counter | проходы/жертвы сторожа |

## Тесты

```bash
cd services/order
../../.venv/bin/python -m pytest tests/ -q
```

- Unit: конфигурация, коды ошибок, схемы, breaker, Kafka-продюсер,
  health/metrics (движок-заглушка), клиент Catalog (стаб на реальных
  сокетах: таймаут, breaker).
- Интеграция (Testcontainers PostgreSQL + Kafka): миграции up/down,
  репозиторий и охраняемые переходы, создание с валидацией Catalog и
  идемпотентностью (в т.ч. конкурентной), атомарность outbox, релей и outage
  (Kafka недоступна → отложенная публикация, ядовитая строка → лимит
  попыток), потребитель исходов и все переходы саги, повторная доставка,
  полный компенсационный путь, сторож.
- Кросс-сервисный сценарий: `tests/test_checkout_e2e.py` в корне репозитория
  запускает order-service и inventory-service вместе и проверяет happy path
  (create → reserved → complete → склад подтверждён) и компенсацию
  (create → reserved → cancel → склад освобождён) со сквозным
  `correlation_id`.
