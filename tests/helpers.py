"""Поддельный Telegram для тестов: запоминает отправленное и умеет изображать сбои."""

import asyncio
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import EditMessageText, GetMe, GetUpdates, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.alerts import Alerts
from app.config import PointConfig, Settings
from app.db import Database
from app.menu import parse_menu
from app.point import Point
from app.runner import build_dispatcher

CLIENT_ID = 777
STAFF_A = -1001
STAFF_B = -1002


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
        result = []
        for m in self.requests:
            if isinstance(m, EditMessageText) or (isinstance(m, SendMessage) and m.chat_id == CLIENT_ID):
                result.append(m.text)
        return result

    def last_screen(self) -> str:
        return self.screens()[-1]


def make_config(slug="a", number=1, staff=STAFF_A, name="Точка А", menu=MENU_A, tz="Europe/Minsk") -> PointConfig:
    return PointConfig(
        slug=slug, name=name, token=token(number), staff_chat_id=staff,
        timezone=ZoneInfo(tz), menu=parse_menu(menu),
    )


class Harness:
    """Один клиент и одна точка: шлёт в бота нажатия так же, как это делает Telegram."""

    def __init__(self, config: PointConfig, data_dir: Path, session: FakeSession | None = None, alerts=None):
        self.session = session or FakeSession()
        self.alert_session = FakeSession()
        self.alerts = alerts or Alerts(
            Settings(alert_bot_token=token(99), dev_chat_id=1),
            bot_factory=lambda t: Bot(token=t, session=self.alert_session),
            batch_seconds=0,
        )
        self.point = Point(config=config, db=Database(data_dir / f"{config.slug}.db"), alerts=self.alerts)
        self.bot = Bot(token=config.token, session=self.session)
        self.dispatcher = None
        self._update_id = 0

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

    async def tap(self, data, age=0, chat_id=CLIENT_ID, chat_type="private") -> None:
        update = self.tap_update(data, age, chat_id, chat_type)
        await self.dispatcher.feed_update(self.bot, update)

    def tap_update(self, data, age=0, chat_id=CLIENT_ID, chat_type="private") -> Update:
        uid = self._next_id()
        return Update(
            update_id=uid,
            callback_query=CallbackQuery(
                id=str(uid),
                from_user=User(id=CLIENT_ID, is_bot=False, first_name="Клиент", username="client"),
                chat_instance="1",
                data=data,
                message=self._message("экран", chat_id, chat_type, age),
            ),
        )

    async def fill_cart_and_reach_confirm(self, name="Иван", minutes="15") -> None:
        """Проходит весь сценарий до экрана подтверждения."""
        await self.text("/start")
        await self.tap("dish:3")  # Чай, один размер, без добавок
        await self.tap("checkout")
        await self.text(name)
        await self.text(minutes)
