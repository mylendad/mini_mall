"""HTTP-эндпоинты заказов.

Маршруты: создание (``POST /orders``, поддержка ``Idempotency-Key``),
чтение (``GET /orders/{id}``, owner-scoped), список (``GET /orders``,
пагинированный, newest first, только свои), завершение
(``POST /orders/{id}/complete``) и отмена (``POST /orders/{id}/cancel``).
"""
