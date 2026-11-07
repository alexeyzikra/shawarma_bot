"""Точка во время работы: её настройки, база и связь с чатами.

Объект Point передаётся в каждый обработчик. Код общий, а данные всегда
берутся из конкретной точки, глобальных переменных с меню или базой нет.
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime

from aiogram import Bot
from aiogram.exceptions import TelegramAPIError, TelegramMigrateToChat, TelegramNetworkError
from aiogram.types import Message

from app.alerts import Alerts
from app.config import PointConfig
from app.db import Database
from app.menu import Menu
from app.telegram import send_reliably


class DeliveryError(Exception):
    """Сообщение не удалось доставить в чат сотрудников."""


@dataclass
class Point:
    config: PointConfig
    db: Database
    alerts: Alerts
    # Источник времени. В автотестах подменяется, чтобы «перематывать» минуты и дни.
    clock: object = time.time
    log: logging.Logger = field(init=False)
    in_trouble: bool = field(default=False, init=False)
    outbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _resolved_chats: dict = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self.log = logging.getLogger(f"point.{self.config.slug}")

    @property
    def slug(self) -> str:
        return self.config.slug

    @property
    def name(self) -> str:
        return self.config.name

    @property
    def menu(self) -> Menu:
        return self.config.menu

    def timestamp(self) -> int:
        return int(self.clock())

    def moment(self, timestamp: int) -> datetime:
        """Переводит сохранённое время во время точки. Не зависит от часового пояса сервера."""
        return datetime.fromtimestamp(timestamp, self.config.timezone)

    def now(self) -> datetime:
        return self.moment(self.timestamp())

    def clock_text(self, timestamp: int) -> str:
        return self.moment(timestamp).strftime("%H:%M")

    # --- Состояние точки для оповещений ---

    def report_trouble(self, text: str) -> None:
        self.in_trouble = True
        self.alerts.notify(f"🔴 {self.name} ({self.slug}): {text}", key=f"{self.slug}:trouble")

    def report_recovered(self) -> None:
        if self.in_trouble:
            self.in_trouble = False
            self.alerts.forget(f"{self.slug}:trouble")
            self.alerts.notify(f"🟢 {self.name} ({self.slug}): снова работает")

    # --- Чаты сотрудников и менеджера ---

    async def resolved_chat(self, configured_id: int) -> int:
        """id чата с учётом того, что Telegram мог его сменить.

        Запись привязана к старому id: если в point.toml указать другой чат,
        устаревшая подмена просто перестанет действовать.
        """
        if configured_id not in self._resolved_chats:
            migrated = await self.db.get_setting(f"migrated_chat:{configured_id}")
            self._resolved_chats[configured_id] = int(migrated) if migrated else configured_id
        return self._resolved_chats[configured_id]

    async def staff_chat_id(self) -> int:
        return await self.resolved_chat(self.config.staff_chat_id)

    async def manager_chat_id(self) -> int:
        return await self.resolved_chat(self.config.manager_chat_id)

    async def apply_chat_migration(self, configured_id: int, new_chat_id: int) -> None:
        """Группа стала супергруппой, и Telegram выдал ей новый id."""
        await self.db.set_setting(f"migrated_chat:{configured_id}", str(new_chat_id))
        self._resolved_chats[configured_id] = new_chat_id
        role = "сотрудников" if configured_id == self.config.staff_chat_id else "менеджера"
        key = "staff_chat_id" if configured_id == self.config.staff_chat_id else "manager_chat_id"
        self.alerts.notify(
            f"ℹ️ {self.name} ({self.slug}): Telegram сменил id чата {role} на {new_chat_id}. "
            f"Бот переключился сам, но лучше обнови {key} в point.toml."
        )

    async def send_to_staff(self, bot: Bot, text: str, **kwargs) -> Message:
        """Отправляет в чат сотрудников или вызывает DeliveryError."""
        configured = self.config.staff_chat_id
        try:
            try:
                return await send_reliably(bot, await self.resolved_chat(configured), text, **kwargs)
            except TelegramMigrateToChat as error:
                await self.apply_chat_migration(configured, error.migrate_to_chat_id)
                return await send_reliably(bot, await self.resolved_chat(configured), text, **kwargs)
        except (TelegramAPIError, TelegramNetworkError) as error:
            raise DeliveryError(str(error)) from error
