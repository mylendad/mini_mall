"""Интеграционные тесты Kafka: релей, outage, потребитель исходов (фазы 4-7).

Релей публикует обе строки outbox ровно один раз в свои топики с
контрактными payload'ами (задача 4.3); outage не ломает синхронный путь,
ядовитая строка упирается в лимит попыток (задача 4.4); потребитель исходов
переводит заказ и идемпотентен по event_id (задача 5.3); полный
компенсационный путь против реального Kafka (задача 6.3).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.usefixtures("db_engine", "kafka_bootstrap")


@pytest.fixture(autouse=True)
def _clean(clean_db):
    """Чистит таблицы между Kafka-тестами (shared consumer group/topic)."""
    yield


def _session(db_engine) -> AsyncSession:
    return async_sessionmaker(db_engine, expire_on_commit=False)()


def _outcome(
    event_type: str, order_id: str, correlation_id: str, *, sku: str = "SKU-X"
) -> dict:
    """Конверт исхода Inventory в контракте inventory-service."""
    return {
        "event_id": str(uuid.uuid4()),
        "event_type": event_type,
        "event_version": 1,
        "producer": "inventory-service",
        "correlation_id": correlation_id,
        "occurred_at": "2026-11-20T10:00:00Z",
        "payload": {
            "order_id": order_id,
            "sku": sku,
            "quantity": 1,
            "status": "active",
        },
    }


def _bootstrap() -> str:
    from app.config import settings

    return settings.kafka_bootstrap_servers


@pytest_asyncio.fixture
async def topics(kafka_bootstrap):
    """Создаёт inventory.commands / inventory.events / order.events."""
    from aiokafka.admin import AIOKafkaAdminClient, NewTopic
    from aiokafka.errors import TopicAlreadyExistsError

    from app.config import settings

    admin = AIOKafkaAdminClient(bootstrap_servers=kafka_bootstrap)
    await admin.start()
    try:
        for name in (
            settings.inventory_commands_topic,
            settings.inventory_events_topic,
            settings.order_events_topic,
        ):
            try:
                await admin.create_topics(
                    [NewTopic(name, num_partitions=1, replication_factor=1)]
                )
            except TopicAlreadyExistsError:
                pass
    finally:
        await admin.close()
    return settings


async def _consume_events(bootstrap: str, topic: str, timeout: float = 20.0) -> list[dict]:
    from aiokafka import AIOKafkaConsumer

    consumer = AIOKafkaConsumer(
        topic,
        bootstrap_servers=bootstrap,
        group_id=f"test-{uuid.uuid4()}",
        auto_offset_reset="earliest",
        value_deserializer=lambda v: json.loads(v.decode("utf-8")),
    )
    await asyncio.wait_for(consumer.start(), timeout)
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


async def _publish(bootstrap: str, topic: str, message: dict) -> None:
    from aiokafka import AIOKafkaProducer

    producer = AIOKafkaProducer(
        bootstrap_servers=bootstrap,
        value_serializer=lambda v: json.dumps(v).encode("utf-8"),
    )
    await producer.start()
    try:
        await producer.send_and_wait(topic, value=message)
    finally:
        await producer.stop()


async def _run_relay_once(db_engine) -> tuple[int, int]:
    from app import kafka
    from app.services.relay import process_outbox

    producer = kafka.create_producer()
    await producer.start()
    try:
        async with _session(db_engine) as db:
            return await process_outbox(db, producer)
    finally:
        await producer.stop()


class _HappyCatalog:
    """Каталог-заглушка: один активный продукт."""

    def __init__(self, sku: str = "SKU-H", price: str = "1.00"):
        self.product = CatalogProduct(
            product_id=uuid.uuid4(),
            sku=sku,
            unit_price=Decimal(price),
            currency="RUB",
            is_active=True,
        )

    async def fetch_product(self, product_id: uuid.UUID) -> CatalogProduct:
        return self.product


from app.services.catalog_client import CatalogProduct


async def _create_order(db_engine, *, sku: str = "SKU-H") -> tuple[uuid.UUID, uuid.UUID]:
    """Создаёт заказ через сервис; возвращает (order_id, user_id)."""
    from app.schemas.orders import OrderCreate, OrderItemCreate
    from app.services.orders import OrderService

    correlation_id = uuid.uuid4()
    catalog = _HappyCatalog(sku)
    async with _session(db_engine) as db:
        service = OrderService(db, catalog)
        order = await service.create(
            user_id=uuid.uuid4(),
            payload=OrderCreate(
                items=[
                    OrderItemCreate(product_id=catalog.product.product_id, quantity=1)
                ]
            ),
            correlation_id=correlation_id,
        )
    return order.id, order.user_id


async def _wait_for_status(
    db_engine, order_id: uuid.UUID, status: str, attempts: int = 40
) -> None:
    from app.repositories.order_repo import OrderRepository

    for _ in range(attempts):
        async with _session(db_engine) as db:
            refreshed = await OrderRepository(db).get_by_id(order_id)
        if refreshed.status == status:
            return
        await asyncio.sleep(0.5)
    raise AssertionError(f"order did not reach {status}: stays {refreshed.status}")


class TestRelay:
    async def test_outbox_rows_published_once_with_topics(self, db_engine, topics) -> None:
        """Задача 4.3: обе строки публикуются один раз в правильные топики."""
        from app.config import settings
        from app.models.outbox import OrderOutbox
        from app.schemas.orders import OrderCreate, OrderItemCreate
        from app.services.events import (
            ORDER_CREATED,
            enqueue_event,
            order_event_envelope,
        )
        from app.services.orders import OrderService

        correlation_id = str(uuid.uuid4())
        catalog = _HappyCatalog("SKU-K", "10.00")
        async with _session(db_engine) as db:
            service = OrderService(db, catalog)
            order = await service.create(
                user_id=uuid.uuid4(),
                payload=OrderCreate(
                    items=[
                        OrderItemCreate(
                            product_id=catalog.product.product_id, quantity=2
                        )
                    ]
                ),
                correlation_id=uuid.UUID(correlation_id),
            )
            # Дополнительное событие заказа во второй строке outbox.
            await enqueue_event(
                db,
                order_event_envelope(
                    ORDER_CREATED, order, correlation_id=uuid.UUID(correlation_id)
                ),
                topic=settings.order_events_topic,
            )
            await db.commit()

        processed, failed = await _run_relay_once(db_engine)
        assert processed == 3  # reserve-команда + два order.created
        assert failed == 0

        async with _session(db_engine) as db:
            rows = list((await db.execute(select(OrderOutbox))).scalars())
        assert all(r.status == "processed" for r in rows)

        # inventory.commands: ровно один reserve с контрактным payload.
        commands = await _consume_events(
            _bootstrap(), settings.inventory_commands_topic
        )
        reserves = [e for e in commands if e.get("command") == "reserve"]
        assert len(reserves) == 1
        payload = reserves[0]  # на проводе — плоский payload команды
        assert {
            "event_id",
            "command",
            "order_id",
            "items",
            "saga_ref",
            "correlation_id",
        } <= set(payload)
        assert payload["items"] == [{"sku": "SKU-K", "quantity": 2}]
        assert payload["saga_ref"] == payload["order_id"] == str(order.id)
        assert payload["correlation_id"] == correlation_id

        # order.events: ровно два order.created (внутренний + добавленный).
        events = await _consume_events(_bootstrap(), settings.order_events_topic)
        created = [e for e in events if e["event_type"] == ORDER_CREATED]
        assert len(created) == 2

        # Повторный проход релея ничего не публикует (строки processed).
        processed2, _ = await _run_relay_once(db_engine)
        assert processed2 == 0


class TestOutageSemantics:
    async def test_creation_succeeds_rows_pending_backlog_published(
        self, db_engine, topics
    ) -> None:
        """Задача 4.4: Kafka недоступна -> строки ждут; восстановление -> публикация."""
        from app.config import settings
        from app.models.outbox import OrderOutbox
        from app.services.events import ORDER_CREATED
        from app.services.relay import process_outbox

        _order_id, _ = await _create_order(db_engine, sku="SKU-OUT")

        class _DeadProducer:
            async def send_and_wait(self, *args, **kwargs):
                raise ConnectionError("kafka is down")

        async with _session(db_engine) as db:
            processed, failed = await process_outbox(db, _DeadProducer())
            rows = list((await db.execute(select(OrderOutbox))).scalars())
        assert processed == 0
        assert failed >= 1
        pending = [r for r in rows if r.status == "pending"]
        assert len(pending) == 2
        assert all(r.last_error for r in pending)

        # Восстановление: настоящий брокер — релей публикует накопленное.
        processed, _ = await _run_relay_once(db_engine)
        assert processed == 2

        events = await _consume_events(_bootstrap(), settings.order_events_topic)
        assert any(e["event_type"] == ORDER_CREATED for e in events)

    async def test_poison_row_capped_and_does_not_block(self, db_engine, topics) -> None:
        """Задача 4.4: ядовитая строка упирается в лимит, не блокируя очередь."""
        from app import kafka
        from app.config import settings
        from app.models.outbox import OrderOutbox
        from app.services.events import build_envelope
        from app.services.relay import process_outbox

        monkey_max = 2
        original = settings.outbox_max_attempts
        settings.outbox_max_attempts = monkey_max
        try:
            bad = OrderOutbox(
                event_id=uuid.uuid4(),
                topic="inventory.commands",
                envelope={"event_type": "broken"},
            )  # не проходит валидацию EventEnvelope
            good_envelope = build_envelope("order.test", {"x": 1})
            good = OrderOutbox(
                event_id=good_envelope.event_id,
                topic="order.events",
                envelope=good_envelope.model_dump(mode="json"),
            )
            async with _session(db_engine) as db:
                db.add_all([bad, good])
                await db.commit()

            producer = kafka.create_producer()
            await producer.start()
            try:
                async with _session(db_engine) as db:
                    await process_outbox(db, producer)
                async with _session(db_engine) as db:
                    rows = {
                        r.event_id: r
                        for r in (await db.execute(select(OrderOutbox))).scalars()
                    }
                    assert rows[bad.event_id].attempt_count == 1
                    assert rows[good.event_id].status == "processed"
                # Второй проход: плохая строка достигает max_attempts.
                async with _session(db_engine) as db:
                    await process_outbox(db, producer)
                async with _session(db_engine) as db:
                    rows = {
                        r.event_id: r
                        for r in (await db.execute(select(OrderOutbox))).scalars()
                    }
                    bad_row = rows[bad.event_id]
                    assert bad_row.attempt_count == monkey_max
                    assert bad_row.last_error
                    assert bad_row.status == "pending"  # observable, не удалена
            finally:
                await producer.stop()
        finally:
            settings.outbox_max_attempts = original


@pytest_asyncio.fixture
async def consumer_task(topics):
    """Запущенный потребитель исходов; останавливается после теста."""
    from app.services.consumer import consume_outcomes

    stop_event = asyncio.Event()
    task = asyncio.create_task(consume_outcomes(stop_event))
    await asyncio.sleep(2.0)  # дать rebalance завершиться
    yield task
    stop_event.set()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


class TestConsumer:
    async def test_reserved_outcome_advances_order(
        self, db_engine, topics, consumer_task
    ) -> None:
        """Задача 5.1: ``inventory.reserved`` по Kafka переводит pending → reserved."""
        order_id, _ = await _create_order(db_engine, sku="SKU-C")
        await _publish(
            _bootstrap(),
            topics.inventory_events_topic,
            _outcome("inventory.reserved", str(order_id), str(uuid.uuid4())),
        )
        await _wait_for_status(db_engine, order_id, "reserved")

    async def test_duplicate_outcome_advances_exactly_once(
        self, db_engine, topics, consumer_task
    ) -> None:
        """Задача 5.3: повторная доставка того же event_id — переход ровно один."""
        from app.models.outbox import OrderOutbox
        from app.repositories.order_repo import OrderRepository

        order_id, _ = await _create_order(db_engine, sku="SKU-D")
        outcome = _outcome("inventory.reserved", str(order_id), str(uuid.uuid4()))
        for _ in range(2):  # повторная доставка: один и тот же event_id
            await _publish(_bootstrap(), topics.inventory_events_topic, outcome)

        await _wait_for_status(db_engine, order_id, "reserved")
        await asyncio.sleep(2.0)  # дать время обработать повторную доставку

        async with _session(db_engine) as db:
            refreshed = await OrderRepository(db).get_by_id(order_id)
            rows = list(
                (await db.execute(
                    select(OrderOutbox).where(
                        OrderOutbox.topic == topics.order_events_topic
                    )
                )).scalars()
            )
        assert refreshed.status == "reserved"  # без двойного перехода
        reserved_events = [
            r for r in rows if r.envelope["event_type"] == "order.reserved"
        ]
        assert len(reserved_events) == 1


class TestCompensationPath:
    async def test_full_compensation_against_real_kafka(
        self, db_engine, topics, consumer_task
    ) -> None:
        """Задача 6.3: create → reserved → cancel → release → released → cancelled."""
        from app.repositories.order_repo import OrderRepository
        from app.schemas.orders import OrderCreate, OrderItemCreate
        from app.services.orders import OrderService

        correlation_id = str(uuid.uuid4())
        catalog = _HappyCatalog("SKU-COMP", "5.00")
        async with _session(db_engine) as db:
            service = OrderService(db, catalog)
            order = await service.create(
                user_id=uuid.uuid4(),
                payload=OrderCreate(
                    items=[
                        OrderItemCreate(
                            product_id=catalog.product.product_id, quantity=1
                        )
                    ]
                ),
                correlation_id=uuid.UUID(correlation_id),
            )
        order_id, user_id = order.id, order.user_id

        # Релей публикует reserve-команду, исход reserved переводит заказ.
        await _run_relay_once(db_engine)
        await _publish(
            _bootstrap(),
            topics.inventory_events_topic,
            _outcome(
                "inventory.reserved", str(order_id), correlation_id, sku="SKU-COMP"
            ),
        )
        await _wait_for_status(db_engine, order_id, "reserved")

        # Отмена (тот же correlation_id, что и создание — сквозная корреляция).
        async with _session(db_engine) as db:
            service = OrderService(db, None)
            await service.cancel(
                order_id, user_id=user_id, correlation_id=uuid.UUID(correlation_id)
            )
        async with _session(db_engine) as db:
            refreshed = await OrderRepository(db).get_by_id(order_id)
        assert refreshed.status == "cancelling"  # терминальный — только от исхода

        # Релей публикует release-команду в inventory.commands.
        await _run_relay_once(db_engine)
        commands = await _consume_events(
            _bootstrap(), topics.inventory_commands_topic
        )
        releases = [e for e in commands if e.get("command") == "release"]
        assert len(releases) == 1
        payload = releases[0]  # на проводе — плоский payload команды
        assert payload["order_id"] == payload["saga_ref"] == str(order_id)
        assert payload["correlation_id"] == correlation_id
        assert payload["items"] == [{"sku": "SKU-COMP", "quantity": 1}]

        # Исход released → заказ cancelled.
        await _publish(
            _bootstrap(),
            topics.inventory_events_topic,
            _outcome(
                "inventory.released", str(order_id), correlation_id, sku="SKU-COMP"
            ),
        )
        await _wait_for_status(db_engine, order_id, "cancelled")
