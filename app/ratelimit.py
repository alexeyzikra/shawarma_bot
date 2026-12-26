"""Защита от спама: названия событий для скользящего окна и понятные тексты.

Само окно хранится в базе точки (таблица rate_events), а общий лимит
поддержки для чата разработчика — в Alerts. Здесь только общие имена и фразы,
чтобы обработчики и база не зависели друг от друга.
"""

SUPPORT = "support"
ORDER_CREATE = "order_create"
ORDER_CANCEL = "order_cancel"


def wait_text(seconds: int) -> str:
    """Сколько примерно ждать, без сложного склонения числительных."""
    minutes = max(1, (max(0, int(seconds)) + 59) // 60)
    return f"примерно через {minutes} мин."


def support_user_limited(retry_after: int) -> str:
    return (
        "Слишком часто. Вы недавно уже писали в поддержку — "
        f"попробуйте, пожалуйста, ещё раз {wait_text(retry_after)}."
    )


def support_global_limited() -> str:
    return (
        "Сейчас в поддержку пришло слишком много сообщений. "
        "Пожалуйста, напишите ещё раз чуть позже — через несколько минут."
    )


def order_create_limited(retry_after: int) -> str:
    return (
        "Слишком часто оформляете заказы. "
        f"Новый заказ можно будет оформить {wait_text(retry_after)}."
    )


def order_cancel_limited(retry_after: int) -> str:
    return (
        "Слишком часто отменяете заказы. "
        f"Этот заказ пока остаётся в силе; попробуйте отменить его ещё раз {wait_text(retry_after)}."
    )
