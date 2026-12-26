"""Оповещения разработчику через отдельного служебного бота.

Почему отдельный бот, а не бот точки:
- если у точки отозван токен, её собственный бот ничего отправить не сможет;
- бот не может написать первым, поэтому пришлось бы нажимать /start в каждом.

Оповещения идут через очередь: сбой отправки никогда не мешает заказам.
Если нет интернета, сообщения подождут в очереди и уйдут одним пакетом,
а не десятками отдельных сообщений от каждой точки.
"""

import asyncio
import logging
import time
from collections import deque

from app.config import Settings
from app.logs import mask_tokens
from app.telegram import make_bot, send_reliably

log = logging.getLogger("alerts")

# Одинаковая проблема напоминает о себе не чаще этого срока.
REPEAT_AFTER_SECONDS = 30 * 60
MAX_TEXT = 3500

# Результат отправки сообщения в поддержку.
SUPPORT_SENT = "sent"
SUPPORT_LIMITED = "limited"
SUPPORT_FAILED = "failed"


class Alerts:
    def __init__(self, settings: Settings, bot_factory=make_bot, batch_seconds: float = 2, retry_seconds: float = 60):
        self._chat_id = settings.dev_chat_id
        self._bot = bot_factory(settings.alert_bot_token) if settings.alert_bot_token else None
        self._queue: deque[str] = deque(maxlen=200)
        self._wake = asyncio.Event()
        self._last_sent: dict[str, float] = {}
        self._batch_seconds = batch_seconds
        self._retry_seconds = retry_seconds
        # Поддержка не попадает в очередь аварий и не может её вытеснить.
        # Общий лимит на процесс защищает чат разработчика от потока с многих аккаунтов.
        self._support_global_limit = max(1, int(settings.support_global_limit))
        self._support_window = max(1, int(settings.support_global_window_minutes)) * 60
        self._support_times: deque[int] = deque()

    @property
    def enabled(self) -> bool:
        return self._bot is not None

    def notify(self, text: str, key: str | None = None) -> None:
        """Ставит оповещение в очередь. Никогда не ждёт и не вызывает ошибок."""
        if key is not None:
            now = time.monotonic()
            last = self._last_sent.get(key)
            if last is not None and now - last < REPEAT_AFTER_SECONDS:
                return
            self._last_sent[key] = now
        # Маскируем до обрезки: иначе обрезанный токен мог бы попасть в текст
        # в виде, который уже не распознается шаблоном.
        text = mask_tokens(text)
        log.warning("%s", text)
        if self.enabled:
            self._queue.append(text[:MAX_TEXT])
            self._wake.set()

    def _take_support_slot(self, now: int) -> bool:
        """Занимает место в общем окне поддержки. Место занимаем до отправки,
        чтобы одновременные обращения с разных точек не обошли лимит."""
        cutoff = now - self._support_window
        while self._support_times and self._support_times[0] <= cutoff:
            self._support_times.popleft()
        if len(self._support_times) >= self._support_global_limit:
            return False
        self._support_times.append(now)
        return True

    async def send_support(self, text: str, now: int | None = None) -> str:
        """Отправляет обращение в поддержку без очереди аварий.

        Возвращает SUPPORT_SENT, SUPPORT_LIMITED (общий лимит процесса) или
        SUPPORT_FAILED. Время можно передать из точки, чтобы тесты умели его
        перематывать; без него берётся обычное время процесса.
        """
        if not self.enabled:
            return SUPPORT_FAILED
        moment = int(time.time()) if now is None else int(now)
        if not self._take_support_slot(moment):
            return SUPPORT_LIMITED
        text = mask_tokens(text)
        try:
            await send_reliably(self._bot, self._chat_id, text[:MAX_TEXT])
            return SUPPORT_SENT
        except Exception as error:  # noqa: BLE001 - любая неудача означает одно: не доставлено
            log.error("Не удалось отправить сообщение служебным ботом: %s", error)
            return SUPPORT_FAILED

    async def send_now(self, text: str, now: int | None = None) -> bool:
        """Совместимость: сообщает только, доставлено ли сообщение."""
        return await self.send_support(text, now=now) == SUPPORT_SENT

    def forget(self, key: str) -> None:
        """Проблема решена: если она повторится, сообщить о ней нужно сразу."""
        self._last_sent.pop(key, None)

    def _next_batch(self) -> list[str]:
        """Выбирает из очереди столько сообщений, сколько поместится в одно. Не удаляет их."""
        parts, length = [], 0
        for text in self._queue:
            if parts and length + len(text) > MAX_TEXT:
                break
            parts.append(text)
            length += len(text) + 2
        return parts

    async def _send_pending(self) -> None:
        while self._queue:
            batch = self._next_batch()
            await send_reliably(self._bot, self._chat_id, "\n\n".join(batch), attempts=1)
            # Удаляем только после успешной отправки, чтобы при сбое ничего не потерять.
            for _ in batch:
                self._queue.popleft()

    async def run(self) -> None:
        """Фоновая задача: отправляет накопленные оповещения."""
        if not self.enabled:
            return
        while True:
            await self._wake.wait()
            self._wake.clear()
            await asyncio.sleep(self._batch_seconds)
            while self._queue:
                try:
                    await self._send_pending()
                except Exception as error:  # noqa: BLE001 - нет связи: подождём и попробуем снова
                    log.error("Оповещение не отправлено, повторю позже (проверить: python -m app check): %s", error)
                    await asyncio.sleep(self._retry_seconds)

    async def close(self, flush_timeout: float = 5) -> None:
        """Перед остановкой пробует отправить остаток очереди."""
        if not self.enabled:
            return
        try:
            await asyncio.wait_for(self._send_pending(), flush_timeout)
        except Exception as error:  # noqa: BLE001 - программа и так завершается
            log.error("Не все оповещения отправлены перед остановкой: %s", error)
        await self._bot.session.close()
