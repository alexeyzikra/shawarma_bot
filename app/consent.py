"""Согласие с правилами заказа и политикой конфиденциальности.

Оба документа лежат на одной странице и принимаются одной кнопкой. Дальше в коде
«политика» означает эту страницу целиком. Пока клиент её не принял, вместо меню он видит экран согласия, а его данные
в базу не пишутся. Проверка стоит в одном месте — перед всеми обработчиками
клиента. Поэтому новую кнопку нельзя случайно забыть закрыть: наоборот, доступ без
согласия надо разрешить явно пометкой WITHOUT_CONSENT.
"""

import hashlib

from aiogram.dispatcher.flags import get_flag
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from app.config import Privacy
from app.point import Point
from app.telegram import ack, show

# Пометка для обработчиков, которые работают и без согласия.
WITHOUT_CONSENT = {"without_consent": True}
ACCEPT_PREFIX = "privacy_ok:"
POLICY_BUTTON = "📄 Правила и политика"
ACCEPT_BUTTON = "✅ Принимаю, продолжить"
# Действует для всех ботов, у которых нет своей политики.
TELEGRAM_STANDARD_POLICY = "https://telegram.org/privacy-tpa"


def policy_key(privacy: Privacy) -> str:
    """Короткая метка политики для кнопки. По ней видно, что кнопка от старой версии."""
    return hashlib.sha256(f"{privacy.url}|{privacy.version}".encode()).hexdigest()[:12]


async def has_consent(point: Point, user_id: int) -> bool:
    """Принял ли клиент текущую политику. Если она не настроена, спрашивать нечего."""
    privacy = point.config.privacy
    if privacy is None:
        return True
    return (privacy.url, privacy.version) in await point.db.privacy_consents(user_id)


def policy_keyboard(privacy: Privacy, with_accept: bool) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=POLICY_BUTTON, url=privacy.url)]]
    if with_accept:
        rows.append([InlineKeyboardButton(text=ACCEPT_BUTTON, callback_data=ACCEPT_PREFIX + policy_key(privacy))])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def consent_screen(point: Point, user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    """Текст и кнопки экрана согласия. Вызывается, только когда политика настроена."""
    if await point.db.privacy_consents(user_id):
        intro = "Мы обновили правила заказа и политику конфиденциальности."
    else:
        intro = f"Привет! Это бот для предварительного заказа в «{point.name}» 🌯"
    text = (
        f"{intro}\n\n"
        "Нажимая «Принимаю», вы соглашаетесь с правилами заказа и обработкой ваших персональных данных: "
        "имени, ника и ID в Telegram, истории заказов. Вы также соглашаетесь получать сообщения о новинках и акциях — "
        "отказаться от них можно в любой момент, на ваши заказы это не повлияет. Подробности по ссылке."
    )
    return text, policy_keyboard(point.config.privacy, with_accept=True)


class ConsentGate(BaseMiddleware):
    """Не пускает к обработчику клиента, пока политика не принята."""

    async def __call__(self, handler, event, data):
        point: Point = data["point"]
        if get_flag(data, "without_consent") or await has_consent(point, event.from_user.id):
            return await handler(event, data)
        text, keyboard = await consent_screen(point, event.from_user.id)
        if isinstance(event, CallbackQuery):
            await show(event, text, keyboard)
            await ack(event)
        else:
            await event.answer(text, reply_markup=keyboard)
        return None
