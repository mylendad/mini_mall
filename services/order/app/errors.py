"""Маппер ошибок заказов.

Формат ответа и каталог кодов заданы в ``common.errors``; здесь сервис
собирает пару «код ↔ статус ↔ сообщение» для своих ошибок. Заголовок
``X-User-ID`` проверяется общими кодами ``MISSING_USER_CONTEXT`` /
``INVALID_USER_CONTEXT`` (identity принадлежит шлюзу). Недоступность Catalog —
локальный код ``CATALOG_UNAVAILABLE`` → 503 (единственный потребитель, в общий
каталог не добавляем).
"""

from __future__ import annotations

from common.errors import error_detail

#: Локальный код недоступности Catalog (404/422 продукта Catalog маппятся
#: сами; сюда попадают только сетевые сбои и открытый breaker).
CATALOG_UNAVAILABLE = "CATALOG_UNAVAILABLE"


class CatalogUnavailable(Exception):
    """Catalog недоступен (сеть, таймаут, 5xx или открытый breaker) -> 503."""

    def detail(self) -> dict:
        """Стандартный блок ``error`` для ответа API."""
        return error_detail(
            CATALOG_UNAVAILABLE, "Catalog is temporarily unavailable"
        )
