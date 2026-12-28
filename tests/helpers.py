"""Поддельный Telegram для тестов: запоминает отправленное и умеет изображать сбои."""

import asyncio
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, GetMe, GetUpdates, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.alerts import Alerts
from app.config import Limits, PointConfig, Settings, Timers
from app.db import Database
from app.hours import parse_schedule
from app.marketing import MarketingConfig
from app.menu import parse_menu
from app.point import Point
from app.maintenance import run_maintenance
from app.runner import build_dispatcher

CLIENT_ID = 777
MANAGER_ID = 700
STAFF_A = -1001
STAFF_B = -1002
ALL_DAY = {"default": "00:00-24:00"}


def token(number: int) -> str:
    return f"{100000 + number}:{'A' * 35}"


MENU_A = {
    "category": [
        {"id": "shaurma", "title": "Шаурма", "extras": True},
        {"id": "drinks", "title": "Напитки"},
    ],
    "dish": [
        {"id": 1, "category": "shaurma", "name": "С курицей",
         "sizes": [{"label": "350г", "price": 10.0}, {"label": "450г", "price": 12.5}]},
        {"id": 2, "category": "shaurma", "name": "Терияки", "sizes": [{"label": "350г", "price": 12.0}]},
        {"id": 3, "category": "drinks", "name": "Чай", "sizes": [{"label": "", "price": 2.1}]},
    ],
    "extra": [{"id": 1, "name": "Сыр", "price": 2.0}, {"id": 2, "name": "Грибы", "price": 1.5}],
}

MENU_B = {
    "category": [{"id": "burgers", "title": "Бургеры"}],
    "dish": [{"id": 1, "category": "burgers", "name": "Чизбургер", "sizes": [{"label": "", "price": 8.5}]}],
}


class FakeSession(BaseSession):
    """Заменяет сеть. `fail` — функция: получает запрос и может вернуть ошибку для него."""

    def __init__(self, fail=None, latency: float = 0.005) -> None:
        super().__init__()
        self.requests: list = []
        self.fail = fail
        self.latency = latency
        self.updates: list[Update] = []
        self.polls = 0
        self.closed = False
        self._message_id = 1000

    async def close(self) -> None:
        self.closed = True

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        await asyncio.sleep(self.latency)
        if isinstance(method, GetUpdates):
            self.polls += 1
        error = self.fail(method) if self.fail else None
        if error is not None:
            raise error
        self.requests.append(method)
        if isinstance(method, GetMe):
            return User(id=bot.id, is_bot=True, first_name="bot", username=f"bot{bot.id}")
        if isinstance(method, GetUpdates):
            updates, self.updates = self.updates, []
            return updates
        if isinstance(method, (SendMessage, EditMessageText)):
            self._message_id += 1
            chat = Chat(id=int(method.chat_id or CLIENT_ID), type="private")
            return Message(message_id=self._message_id, date=int(time.time()), chat=chat, text=method.text)
        return True

    # --- Удобные проверки ---

    def sent_to(self, chat_id: int) -> list[str]:
        return [m.text for m in self.requests if isinstance(m, SendMessage) and m.chat_id == chat_id]

    def screens(self) -> list[str]:
        """Всё, что видел клиент: новые сообщения и исправленные экраны."""
        return self.texts_in(CLIENT_ID)

    def texts_in(self, chat_id: int) -> list[str]:
        """Всё, что появлялось в этом чате: новые сообщения и правки."""
        return [m.text for m in self.requests if isinstance(m, (SendMessage, EditMessageText)) and m.chat_id == chat_id]

    def last_in(self, chat_id: int) -> str:
        return self.texts_in(chat_id)[-1]

    def last_keyboard(self, chat_id: int) -> list[str]:
        """Данные кнопок последнего сообщения или правки в этом чате."""
        for m in reversed(self.requests):
            if isinstance(m, (SendMessage, EditMessageText, EditMessageReplyMarkup)) and m.chat_id == chat_id:
                if m.reply_markup is None:
                    return []
                return [button.callback_data for row in m.reply_markup.inline_keyboard for button in row]
        return []

    def buttons_text(self, chat_id: int) -> list[str]:
        for m in reversed(self.requests):
            if isinstance(m, (SendMessage, EditMessageText, EditMessageReplyMarkup)) and m.chat_id == chat_id:
                if m.reply_markup is None:
                    return []
                return [button.text for row in m.reply_markup.inline_keyboard for button in row]
        return []

    def answers(self) -> list[str]:
        """Всплывающие ответы на нажатия кнопок."""
        return [m.text for m in self.requests if isinstance(m, AnswerCallbackQuery) and m.text]

    def last_screen(self) -> str:
        return self.screens()[-1]


def make_config(
    slug="a", number=1, staff=STAFF_A, name="Точка А", menu=MENU_A, tz="Europe/Minsk",
    hours=ALL_DAY, limits=Limits(), timers=Timers(), privacy=None,
) -> PointConfig:
    return PointConfig(
        slug=slug, name=name, token=token(number), staff_chat_id=staff,
        timezone=ZoneInfo(tz), menu=parse_menu(menu), schedule=parse_schedule(hours),
        limits=limits, timers=timers, privacy=privacy,
    )


class Harness:
    """Один клиент и одна точка: шлёт в бота нажатия так же, как это делает Telegram."""

    def __init__(
        self,
        config: PointConfig,
        data_dir: Path,
        session: FakeSession | None = None,
        alerts=None,
        marketing: MarketingConfig | None = None,
    ):
        self.session = session or FakeSession()
        self.alert_session = FakeSession()
        self.alerts = alerts or Alerts(
            Settings(alert_bot_token=token(99), dev_chat_id=1),
            bot_factory=lambda t: Bot(token=t, session=self.alert_session),
            batch_seconds=0,
        )
        self.point = Point(
            config=config,
            db=Database(data_dir / f"{config.slug}.db"),
            alerts=self.alerts,
            marketing=marketing or MarketingConfig(),
        )
        self.bot = Bot(token=config.token, session=self.session)
        self.dispatcher = None
        self._update_id = 0

    def freeze_time(self, moment: float | None = None) -> None:
        """Останавливает часы точки, дальше их двигает advance."""
        self._now = moment if moment is not None else time.time()
        self.point.clock = lambda: self._now

    def advance(self, minutes: float = 0, hours: float = 0, days: float = 0) -> None:
        self._now += minutes * 60 + hours * 3600 + days * 86400

    async def maintenance(self) -> None:
        await run_maintenance(self.point, self.bot)

    async def start(self) -> "Harness":
        await self.point.db.open()
        self.dispatcher, _ = build_dispatcher(self.point)
        return self

    async def stop(self) -> None:
        await self.point.db.close()

    def _next_id(self) -> int:
        self._update_id += 1
        return self._update_id

    def _message(self, text, chat_id=CLIENT_ID, chat_type="private", age=0, user_id=CLIENT_ID) -> Message:
        return Message(
            message_id=1,
            date=int(time.time()) - age,
            chat=Chat(id=chat_id, type=chat_type),
            from_user=User(id=user_id, is_bot=False, first_name="Клиент", username="client"),
            text=text,
        )

    async def text(self, text, chat_id=CLIENT_ID, chat_type="private", user_id=CLIENT_ID) -> None:
        update = Update(update_id=self._next_id(), message=self._message(text, chat_id, chat_type, user_id=user_id))
        await self.dispatcher.feed_update(self.bot, update)

    async def tap(self, data, age=0, chat_id=CLIENT_ID, chat_type="private", user_id=CLIENT_ID, name="Клиент") -> None:
        update = self.tap_update(data, age, chat_id, chat_type, user_id, name)
        await self.dispatcher.feed_update(self.bot, update)

    def tap_update(self, data, age=0, chat_id=CLIENT_ID, chat_type="private", user_id=CLIENT_ID, name="Клиент") -> Update:
        uid = self._next_id()
        return Update(
            update_id=uid,
            callback_query=CallbackQuery(
                id=str(uid),
                from_user=User(id=user_id, is_bot=False, first_name=name, username="client"),
                chat_instance="1",
                data=data,
                message=self._message("экран", chat_id, chat_type, age),
            ),
        )

    async def staff_tap(self, data, name="Петя") -> None:
        """Нажатие сотрудника в чате сотрудников."""
        await self.tap(data, chat_id=self.point.config.staff_chat_id, chat_type="supergroup", user_id=500, name=name)

    async def staff_text(self, text) -> None:
        await self.text(text, chat_id=self.point.config.staff_chat_id, chat_type="supergroup", user_id=500)

    async def manager_text(self, text) -> None:
        """Сообщение доверенного менеджера в его личном чате с ботом."""
        await self.text(text, chat_id=MANAGER_ID, user_id=MANAGER_ID)

    async def manager_tap(self, data) -> None:
        """Нажатие кнопки в личном чате доверенного менеджера."""
        await self.tap(data, chat_id=MANAGER_ID, user_id=MANAGER_ID, name="Менеджер")

    async def place_order(self, name="Иван", minutes="15") -> dict:
        """Полный заказ от клиента до чата сотрудников. Возвращает заказ из базы."""
        await self.fill_cart_and_reach_confirm(name=name, minutes=minutes)
        await self.tap("confirm")
        return (await self.point.db.list_orders())[-1]

    async def fill_cart_and_reach_confirm(self, name="Иван", minutes="15") -> None:
        """Проходит весь сценарий до экрана подтверждения."""
        await self.text("/start")
        await self.tap("dish:3")  # Чай, один размер, без добавок
        await self.tap("checkout")
        await self.text(name)
        await self.text(minutes)
