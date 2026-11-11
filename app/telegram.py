"""Общие помощники для работы с Telegram."""

import asyncio
import os

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import PRODUCTION, TelegramAPIServer
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

# Сколько секунд ждать ответа Telegram на обычный запрос.
# Значение по умолчанию (60) слишком велико: клиент решит, что бот завис.
REQUEST_TIMEOUT = 20
# Если Telegram просит подождать дольше, не держим клиента, а сообщаем о неудаче.
MAX_RETRY_AFTER = 30


def make_bot(token: str) -> Bot:
    """Создаёт бота. Режим разбора HTML не включаем намеренно.

    В сообщения попадает текст клиентов. С HTML имя вроде «Вася <3» ломало бы
    отправку, а ссылки в имени превращались бы в кликабельные. Без него любой
    текст показывается как есть.
    """
    # Адрес можно подменить только для автотестов с локальным поддельным Telegram.
    test_api = os.environ.get("SHAWARMA_TELEGRAM_API")
    api = TelegramAPIServer.from_base(test_api) if test_api else PRODUCTION
    return Bot(token=token, session=AiohttpSession(api=api, timeout=REQUEST_TIMEOUT))


async def send_reliably(bot: Bot, chat_id: int, text: str, attempts: int = 3, **kwargs) -> Message:
    """Отправляет сообщение, переживая короткие сбои сети и ограничения Telegram.

    Ошибки, которые повтором не исправить (бота выгнали из чата), сразу идут
    наверх, чтобы вызывающий код честно сообщил о неудаче.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await bot.send_message(chat_id, text, **kwargs)
        except TelegramRetryAfter as error:
            if attempt == attempts or error.retry_after > MAX_RETRY_AFTER:
                raise
            await asyncio.sleep(error.retry_after)
        except (TelegramNetworkError, TelegramServerError):
            if attempt == attempts:
                raise
            await asyncio.sleep(attempt)
    raise AssertionError("сюда программа дойти не может")


async def ack(callback: CallbackQuery, text: str | None = None, show_alert: bool = False) -> None:
    """Отвечает на нажатие кнопки, чтобы у клиента перестали крутиться часики.

    После простоя бота нажатие могло устареть, и Telegram вернёт ошибку.
    Для клиента это неважно, а основное действие выполнить всё равно нужно.
    """
    try:
        await callback.answer(text, show_alert=show_alert)
    except (TelegramBadRequest, TelegramNetworkError):
        pass


async def show(callback: CallbackQuery, text: str, reply_markup: InlineKeyboardMarkup | None = None) -> None:
    """Показывает экран на месте текущего сообщения, а если нельзя — новым сообщением."""
    message = callback.message
    if isinstance(message, Message):
        try:
            await message.edit_text(text, reply_markup=reply_markup)
            return
        except TelegramBadRequest as error:
            # Экран уже такой же: клиент дважды открыл одно и то же, это не ошибка.
            if "message is not modified" in str(error):
                return
            # Иначе сообщение слишком старое для правки: просто отправим новое.
    await callback.bot.send_message(callback.from_user.id, text, reply_markup=reply_markup)


async def show_keyboard(callback: CallbackQuery, reply_markup: InlineKeyboardMarkup | None) -> None:
    """Меняет только кнопки под сообщением. None убирает их."""
    if not isinstance(callback.message, Message):
        return
    try:
        await callback.message.edit_reply_markup(reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise
