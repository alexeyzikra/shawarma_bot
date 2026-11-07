# Мелкие вспомогательные функции общего назначения.

from aiogram.exceptions import TelegramBadRequest


def format_price(price: float) -> str:
    """Красивое отображение цены: 3.0 -> '3,00 руб.', 12.5 -> '12,50 руб.'"""
    return f"{price:.2f}".replace(".", ",") + " руб."


async def safe_edit_text(message, text, reply_markup=None) -> None:
    """
    Как message.edit_text, но не падает, если клиент дважды подряд открыл
    один и тот же экран (тогда новый текст совпадает со старым, и Telegram
    в ответ присылает ошибку "message is not modified" — это не настоящая
    проблема, экран и так уже показывает нужное, поэтому её можно спокойно
    проигнорировать).
    """
    try:
        await message.edit_text(text, reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise


async def safe_edit_reply_markup(message, reply_markup=None) -> None:
    """То же самое, но для случаев, когда меняется только клавиатура, а не текст."""
    try:
        await message.edit_reply_markup(reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message is not modified" not in str(error):
            raise
