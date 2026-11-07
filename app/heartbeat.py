"""Сигналы «программа жива».

Есть вещи, о которых программа сообщить сама не сможет: если она зависла или
компьютер выключился, писать будет некому. Поэтому за ней следят снаружи:
- systemd перезапускает программу, если сигналы перестали приходить;
- внешний сервис (например, healthchecks.io) пришлёт письмо, если нет связи.
"""

import asyncio
import logging
import os
import shutil
import socket
from pathlib import Path

import aiohttp

from app.alerts import Alerts
from app.config import Settings

log = logging.getLogger("heartbeat")

BEAT_EVERY = 20  # секунд; в файле службы WatchdogSec=60
PING_EVERY_BEATS = 3  # внешний сервис опрашиваем раз в минуту
DISK_EVERY_BEATS = 90  # место на диске проверяем раз в полчаса
LOW_DISK_BYTES = 500 * 1024 * 1024


def notify_systemd(message: str) -> None:
    """Отправляет сообщение systemd. Вне systemd переменной NOTIFY_SOCKET нет, и функция ничего не делает."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(message.encode(), address)
    except OSError as error:
        log.warning("Не удалось отправить сигнал systemd: %s", error)


async def ping_healthcheck(url: str) -> None:
    try:
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(url) as response:
                await response.read()
    except (aiohttp.ClientError, TimeoutError) as error:
        log.warning("Внешний сервис проверки недоступен: %s", error)


def check_disk(path: Path, alerts: Alerts) -> None:
    free = shutil.disk_usage(path).free
    if free < LOW_DISK_BYTES:
        alerts.notify(f"🔴 На диске осталось {free // (1024 * 1024)} МБ. Когда место закончится, заказы перестанут сохраняться!", key="disk")
    else:
        alerts.forget("disk")


async def heartbeat(settings: Settings, alerts: Alerts, home: Path, every: float = BEAT_EVERY) -> None:
    notify_systemd("READY=1")
    beat = 0
    pings: set[asyncio.Task] = set()
    while True:
        notify_systemd("WATCHDOG=1")
        if settings.healthcheck_url and beat % PING_EVERY_BEATS == 0:
            # Отдельной задачей: зависший внешний сервис не должен задерживать сигнал systemd.
            ping = asyncio.create_task(ping_healthcheck(settings.healthcheck_url))
            pings.add(ping)
            ping.add_done_callback(pings.discard)
        if beat % DISK_EVERY_BEATS == 0:
            check_disk(home, alerts)
        beat += 1
        await asyncio.sleep(every)
