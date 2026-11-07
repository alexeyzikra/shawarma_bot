"""Последний рубеж: сюда попадает любая необработанная ошибка в обработчиках.

Ошибка затрагивает только одно нажатие одного клиента. Клиент получает ответ
вместо молчания, разработчик — оповещение, а бот продолжает работать.
"""

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import ErrorEvent

from app.point import Point


async def on_error(event: ErrorEvent, bot: Bot, point: Point) -> bool:
    error = event.exception

    update = event.update
    message = update.message or (update.callback_query.message if update.callback_query else None)
    chat = message.chat if message else None
    user = update.callback_query.from_user if update.callback_query else (message.from_user if message else None)

    # Клиент заблокировал бота: чинить тут нечего.
    if isinstance(error, TelegramForbiddenError) and chat is not None and chat.type == "private":
        point.log.info("Клиент заблокировал бота: %s", error)
        return True

    point.log.error("Ошибка при обработке обновления %s", update.update_id, exc_info=error)
    # В оповещение идёт только тип и текст ошибки, без сообщений клиента.
    point.alerts.notify(
        f"⚠️ {point.name} ({point.slug}): ошибка в обработчике: {type(error).__name__}: {str(error)[:300]}",
        key=f"{point.slug}:handler:{type(error).__name__}",
    )

    if chat is not None and chat.type == "private" and user is not None:
        try:
            await bot.send_message(user.id, "Что-то пошло не так 😔 Наберите /start и попробуйте ещё раз.")
        except Exception as send_error:  # noqa: BLE001 - обработчик ошибок сам падать не должен
            point.log.warning("Не удалось сообщить клиенту об ошибке: %s", send_error)
    return True
