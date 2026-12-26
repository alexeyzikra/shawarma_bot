"""Точка во время работы: её настройки, база и связь с чатом сотрудников.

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
from app.marketing import MarketingConfig
from app.menu import Menu
from app.telegram import send_reliably


REPOST_FLAG = "repost_orders_after_migration"


class DeliveryError(Exception):
    """Сообщение не удалось доставить в чат сотрудников."""


@dataclass
class Point:
    config: PointConfig
    db: Database
    alerts: Alerts
    marketing: MarketingConfig = field(default_factory=MarketingConfig)
    # Источник времени. В автотестах подменяется, чтобы «перематывать» минуты и дни.
    clock: object = time.time
    log: logging.Logger = field(init=False)
    in_trouble: bool = field(default=False, init=False)
    outbox_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)
    _staff_chat_id: int | None = field(default=None, init=False)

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

    # --- Чат сотрудников ---

    def _migration_key(self) -> str:
        return f"migrated_chat:{self.config.staff_chat_id}"

    async def staff_chat_id(self) -> int:
        """id чата сотрудников с учётом того, что Telegram мог его сменить.

        Запись привязана к старому id: если в point.toml указать другой чат,
        устаревшая подмена просто перестанет действовать.
        """
        if self._staff_chat_id is None:
            migrated = await self.db.get_setting(self._migration_key())
            self._staff_chat_id = int(migrated) if migrated else self.config.staff_chat_id
        return self._staff_chat_id

    async def apply_chat_migration(self, new_chat_id: int) -> None:
        """Группа стала супергруппой, и Telegram выдал ей новый id."""
        if await self.staff_chat_id() == new_chat_id:
            return  # уже знаем: о смене могли сообщить и служебное сообщение, и ошибка отправки
        await self.db.set_setting(self._migration_key(), str(new_chat_id))
        # Telegram не присылает нажатия кнопок под сообщениями старой группы.
        # Фоновая задача заново пришлёт незакрытые заказы в новую группу.
        await self.db.set_setting(REPOST_FLAG, "1")
        self._staff_chat_id = new_chat_id
        self.alerts.notify(
            f"ℹ️ {self.name} ({self.slug}): Telegram сменил id чата сотрудников на {new_chat_id}. "
            f"Бот переключился сам, но лучше обнови staff_chat_id в point.toml."
        )

    async def send_to_staff(self, bot: Bot, text: str, **kwargs) -> Message:
        """Отправляет в чат сотрудников или вызывает DeliveryError."""
        try:
            try:
                return await send_reliably(bot, await self.staff_chat_id(), text, **kwargs)
            except TelegramMigrateToChat as error:
                await self.apply_chat_migration(error.migrate_to_chat_id)
                return await send_reliably(bot, await self.staff_chat_id(), text, **kwargs)
        except (TelegramAPIError, TelegramNetworkError) as error:
            raise DeliveryError(str(error)) from error
