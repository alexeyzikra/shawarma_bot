"""Запуск всех точек в одном процессе так, чтобы они не зависели друг от друга.

Каждая точка работает в собственной задаче asyncio со своими ботом, диспетчером
и базой. Если у точки что-то сломалось, задача supervise_point перезапускает
только её, с растущей паузой между попытками.

Схема вложенности:
    run_all            запускает все точки и ждёт сигнала остановки
      supervise_point  вечный цикл: запустил, упало, подождал, запустил снова
        run_bot_once   один запуск бота: получение сообщений и сторож
"""

import asyncio
import logging
import signal
import time
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, Router
from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramMigrateToChat,
    TelegramNetworkError,
    TelegramServerError,
    TelegramUnauthorizedError,
)
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import GetUpdates
from aiogram.types import BotCommand, BotCommandScopeChat, CallbackQuery

from app.alerts import Alerts
from app.broadcast import TrackUsers, broadcast_loop
from app.config import PointConfig, base_dir, load_default_privacy, load_points, load_settings
from app.db import Database
from app.handlers.broadcast import build_broadcast_router
from app.handlers.client import build_client_router
from app.handlers.errors import on_error
from app.handlers.reports import build_reports_router
from app.handlers.staff import build_staff_router
from app.handlers.stats import build_stats_router
from app.heartbeat import heartbeat
from app.logs import mask_tokens
from app.marketing import load_marketing_config
from app.maintenance import maintenance_loop
from app.point import Point
from app.storage import SqliteStorage
from app.telegram import ack, make_bot

log = logging.getLogger("runner")


@dataclass(frozen=True)
class Timing:
    """Все интервалы в секундах. В автотестах подставляются маленькие значения."""

    polling_timeout: int = 10  # сколько Telegram держит запрос новых сообщений
    watchdog_every: float = 10  # как часто сторож проверяет точку
    alert_after: float = 180  # столько молчания до оповещения разработчику
    restart_after: float = 300  # столько молчания до принудительного перезапуска бота
    staff_check_every: float = 600  # как часто проверять, что бот всё ещё в чате сотрудников
    retry_min: float = 5  # первая пауза перед перезапуском упавшего бота
    retry_max: float = 300  # самая длинная пауза
    stable_after: float = 300  # столько проработал без сбоев — считаем, что всё наладилось
    drain_timeout: float = 10  # сколько при остановке ждать незавершённые нажатия
    maintenance_every: float = 20  # как часто проверять напоминания, автоотмену и очередь сообщений


class PollingDead(Exception):
    """Сторож решил, что бот этой точки перестал получать сообщения."""


class PollHealth(BaseRequestMiddleware):
    """Запоминает, когда бот последний раз успешно получил сообщения от Telegram.

    aiogram сам бесконечно повторяет запросы при любых ошибках и никому не
    сообщает о них. Поэтому отозванный токен или второй запущенный экземпляр
    выглядели бы как тихо молчащий бот. Здесь мы подсматриваем за этими запросами.
    """

    def __init__(self) -> None:
        self.last_ok = time.monotonic()
        self.last_error: Exception | None = None

    async def __call__(self, make_request, bot, method):
        if not isinstance(method, GetUpdates):
            return await make_request(bot, method)
        try:
            response = await make_request(bot, method)
        except Exception as error:
            self.last_error = error
            raise
        self.last_ok = time.monotonic()
        self.last_error = None
        return response


class InFlight(BaseMiddleware):
    """Считает нажатия, обрабатываемые прямо сейчас, чтобы при остановке их дождаться."""

    def __init__(self) -> None:
        self.count = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def __call__(self, handler, event, data):
        self.count += 1
        self._idle.clear()
        try:
            return await handler(event, data)
        finally:
            self.count -= 1
            if self.count == 0:
                self._idle.set()

    async def wait_idle(self, timeout: float) -> None:
        try:
            await asyncio.wait_for(self._idle.wait(), timeout)
        except TimeoutError:
            log.warning("Не дождались завершения %s нажатий", self.count)


def describe_error(error: BaseException) -> str:
    return mask_tokens(f"{type(error).__name__}: {error}")[:500]


def build_dispatcher(point: Point) -> tuple[Dispatcher, InFlight]:
    """Собирает диспетчер точки: её хранилище, её данные, общие обработчики."""
    dispatcher = Dispatcher(
        storage=SqliteStorage(point.db),
        # События одного клиента обрабатываются строго по очереди. Так двойное
        # нажатие не создаст два заказа, а быстрые ➕ не потеряют изменения.
        events_isolation=SimpleEventIsolation(),
    )
    dispatcher["point"] = point
    inflight = InFlight()
    dispatcher.update.outer_middleware(inflight)
    dispatcher.errors.register(on_error)
    dispatcher.message.outer_middleware(TrackUsers(point))
    dispatcher.callback_query.outer_middleware(TrackUsers(point))
    # Порядок важен: сначала чат сотрудников, потом клиент. Сообщение из чужого чата
    # не подойдёт первым наборам и дойдёт до клиентского, который работает только в личке.
    dispatcher.include_router(build_staff_router())
    dispatcher.include_router(build_reports_router())
    dispatcher.include_router(build_stats_router())
    dispatcher.include_router(build_broadcast_router())
    dispatcher.include_router(build_client_router())
    dispatcher.include_router(build_fallback_router())
    return dispatcher, inflight


async def _ignore_button(callback: CallbackQuery) -> None:
    await ack(callback)


def build_fallback_router() -> Router:
    """Нажатие в чате, который больше не служебный: хотя бы убираем часики на кнопке."""
    router = Router(name="fallback")
    router.callback_query.register(_ignore_button)
    return router


async def check_staff_chat(point: Point, bot: Bot) -> None:
    """Проверяет, что бот видит чат сотрудников. Лучше узнать сейчас, чем при первом заказе.

    Спрашиваем число участников: ответ простой, разбирать в нём нечего. Если бот
    не в чате, Telegram вернёт ошибку. Сама проверка необязательна, поэтому
    никакой её сбой не должен останавливать приём заказов.
    """
    key = f"{point.slug}:staff_chat"
    try:
        await bot.get_chat_member_count(await point.staff_chat_id())
    except TelegramMigrateToChat as error:
        await point.apply_chat_migration(error.migrate_to_chat_id)
    except (TelegramNetworkError, TelegramServerError):
        pass  # временный сбой связи ничего не говорит о чате, им займётся сторож
    except TelegramAPIError as error:
        point.alerts.notify(
            f"🔴 {point.name} ({point.slug}): бот не видит чат сотрудников, заказы не дойдут! "
            f"{describe_error(error)}",
            key=key,
        )
    except Exception as error:  # noqa: BLE001 - необязательная проверка не должна мешать работе
        point.log.warning("Не удалось проверить чат сотрудников: %s", describe_error(error))
    else:
        point.alerts.forget(key)


async def prepare_bot(point: Point, bot: Bot) -> None:
    """Подготовка перед запуском. Сбой здесь не должен мешать приёму заказов."""
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Начать заказ / открыть меню"),
                BotCommand(command="support", description="Сообщить о проблеме"),
                BotCommand(command="privacy", description="Правила заказа и политика данных"),
            ]
        )
        # Важно: drop_pending_updates=False. С True все нажатия, сделанные пока
        # бот был выключен, молча удалялись бы при каждом перезапуске.
        await bot.delete_webhook(drop_pending_updates=False)
        # В чате сотрудников подсказка показывает его собственные команды.
        await bot.set_my_commands(
            [
                BotCommand(command="stop", description="Стоп-лист: что закончилось"),
                BotCommand(command="blocked", description="Заблокированные клиенты"),
                BotCommand(command="help", description="Как работать с заказами"),
            ],
            scope=BotCommandScopeChat(chat_id=await point.staff_chat_id()),
        )
        # В личном чате у каждого доверенного человека свои подсказки: менеджеры
        # видят /broadcast, зрители статистики — /stats. Списки независимые, поэтому
        # один человек может получить обе команды. Если чат с ботом ещё не открыт,
        # Telegram такую настройку отклонит — это не мешает просто написать команду.
        private_commands: dict[int, list[BotCommand]] = {}
        for manager_id in point.marketing.manager_ids:
            private_commands.setdefault(manager_id, []).append(
                BotCommand(command="broadcast", description="Рассылка клиентам")
            )
        for stats_id in point.marketing.stats_ids:
            private_commands.setdefault(stats_id, []).append(
                BotCommand(command="stats", description="Статистика за 7 дней")
            )
        for user_id, extra_commands in private_commands.items():
            try:
                await bot.set_my_commands(
                    [
                        BotCommand(command="start", description="Начать заказ / открыть меню"),
                        BotCommand(command="support", description="Сообщить о проблеме"),
                        BotCommand(command="privacy", description="Правила заказа и политика данных"),
                        *extra_commands,
                    ],
                    scope=BotCommandScopeChat(chat_id=user_id),
                )
            except TelegramBadRequest as error:
                # Telegram не знает личный чат, пока человек не нажал /start.
                # Это не ошибка: команда заработает, как только он откроет бота.
                if "chat not found" in str(error).lower():
                    point.log.info(
                        "Пользователь %s ещё не открывал чат с ботом: подсказки команд не добавлены",
                        user_id,
                    )
                else:
                    point.log.warning(
                        "Не удалось добавить команды пользователю %s: %s", user_id, describe_error(error)
                    )
            except Exception as error:  # noqa: BLE001 - необязательная подсказка команд
                point.log.warning("Не удалось добавить команды пользователю %s: %s", user_id, error)
    except Exception as error:  # noqa: BLE001 - без подсказки команд заказы всё равно принимаются
        point.log.warning("Подготовка бота прошла не полностью: %s", describe_error(error))
    await check_staff_chat(point, bot)


async def watchdog(point: Point, bot: Bot, health: PollHealth, timing: Timing) -> None:
    """Сторож точки: замечает, что бот перестал получать сообщения."""
    last_staff_check = time.monotonic()
    while True:
        await asyncio.sleep(timing.watchdog_every)
        now = time.monotonic()
        silence = now - health.last_ok
        error_text = describe_error(health.last_error) if health.last_error else "ошибок нет"

        if isinstance(health.last_error, TelegramUnauthorizedError):
            raise PollingDead(f"Telegram не принимает токен, бот не работает. {error_text}")
        if silence >= timing.restart_after:
            raise PollingDead(f"бот не получает сообщения уже {int(silence)} сек. {error_text}")
        if silence >= timing.alert_after:
            point.report_trouble(f"бот не получает сообщения уже {int(silence)} сек. {error_text}")
        elif health.last_error is None:
            point.report_recovered()

        if now - last_staff_check >= timing.staff_check_every:
            last_staff_check = now
            await check_staff_chat(point, bot)


async def run_bot_once(point: Point, bot_factory, stop: asyncio.Event, timing: Timing) -> None:
    """Один запуск бота точки. Заканчивается при сигнале остановки или при ошибке."""
    bot: Bot = bot_factory(point.config.token)
    health = PollHealth()
    bot.session.middleware(health)
    dispatcher, inflight = build_dispatcher(point)
    try:
        # Неверный токен обнаружится здесь и затронет только эту точку.
        await bot.me()
        await prepare_bot(point, bot)
        health.last_ok = time.monotonic()

        polling = asyncio.create_task(
            dispatcher.start_polling(
                bot,
                polling_timeout=timing.polling_timeout,
                # Сигналы остановки ловит run_all: их должен обрабатывать кто-то один.
                handle_signals=False,
                # Соединение закрываем сами, после завершения начатых нажатий.
                close_bot_session=False,
            ),
            name=f"polling-{point.slug}",
        )
        guard = asyncio.create_task(watchdog(point, bot, health, timing), name=f"watchdog-{point.slug}")
        background = asyncio.create_task(
            maintenance_loop(point, bot, timing.maintenance_every), name=f"maintenance-{point.slug}"
        )
        broadcasts = asyncio.create_task(
            broadcast_loop(point, bot), name=f"broadcast-{point.slug}"
        )
        stopper = asyncio.create_task(stop.wait(), name=f"stop-{point.slug}")
        tasks = (polling, guard, background, broadcasts, stopper)
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if not polling.done():
                try:
                    await asyncio.wait_for(dispatcher.stop_polling(), timing.drain_timeout)
                except (RuntimeError, TimeoutError):
                    polling.cancel()
            guard.cancel()
            background.cancel()
            broadcasts.cancel()
            stopper.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        # Сюда попадаем, если упал сторож или сам приём сообщений.
        for task in (guard, polling):
            if not task.cancelled() and task.exception() is not None:
                raise task.exception()
    finally:
        await inflight.wait_idle(timing.drain_timeout)
        await bot.session.close()


async def supervise_point(point: Point, bot_factory, stop: asyncio.Event, timing: Timing) -> None:
    """Держит точку запущенной. Никакая ошибка отсюда наружу не выходит, поэтому другие точки не страдают."""
    delay = timing.retry_min
    failures = 0
    try:
        while not stop.is_set():
            started = time.monotonic()
            try:
                await point.db.open()
                await run_bot_once(point, bot_factory, stop, timing)
                if stop.is_set():
                    break
                error_text = "приём сообщений неожиданно завершился"
                certain = False
            except Exception as error:  # noqa: BLE001 - смысл этой функции в том, чтобы ловить любые сбои
                point.log.error("Бот остановился: %s", describe_error(error))
                error_text = str(error) if isinstance(error, PollingDead) else describe_error(error)
                certain = isinstance(error, (PollingDead, TelegramUnauthorizedError))

            if time.monotonic() - started >= timing.stable_after:
                delay, failures = timing.retry_min, 0
            failures += 1
            # Один короткий сбой сети при запуске не повод будить разработчика.
            if certain or failures >= 2:
                point.report_trouble(f"{error_text}. Следующая попытка через {int(delay)} сек.")
            try:
                await asyncio.wait_for(stop.wait(), delay)
            except TimeoutError:
                pass
            delay = min(delay * 2, timing.retry_max)
    finally:
        try:
            await point.db.close()
        except Exception as error:  # noqa: BLE001 - программа и так завершается
            point.log.error("База закрылась с ошибкой: %s", describe_error(error))


async def run_points(
    configs: list[PointConfig],
    alerts: Alerts,
    stop: asyncio.Event,
    data_dir,
    bot_factory=make_bot,
    timing: Timing = Timing(),
) -> None:
    """Запускает все точки и ждёт, пока они все завершатся после сигнала остановки."""
    marketing_by_slug = {}
    for config in configs:
        marketing, error = load_marketing_config(base_dir() / "points" / config.slug / "marketing.toml")
        if error:
            log.error("Точка %s: рассылки выключены: %s", config.slug, error)
            alerts.notify(
                f"⚠️ {config.name} ({config.slug}): marketing.toml: {error}. Рассылки выключены.",
                key=f"{config.slug}:marketing",
            )
        else:
            alerts.forget(f"{config.slug}:marketing")
        marketing_by_slug[config.slug] = marketing

    supervisors = [
        asyncio.create_task(
            supervise_point(
                Point(
                    config=config,
                    db=Database(data_dir / f"{config.slug}.db"),
                    alerts=alerts,
                    marketing=marketing_by_slug[config.slug],
                ),
                bot_factory,
                stop,
                timing,
            ),
            name=f"supervise-{config.slug}",
        )
        for config in configs
    ]
    await stop.wait()
    if not supervisors:  # ни одна точка не прошла проверку настроек
        return
    _, pending = await asyncio.wait(supervisors, timeout=timing.drain_timeout * 3)
    for task in pending:
        log.error("Задача %s не остановилась вовремя", task.get_name())
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)


async def run_all() -> int:
    """Основной режим работы программы."""
    home = base_dir()
    settings, settings_error = load_settings(home / "settings.toml")
    if settings_error:
        log.error("%s", settings_error)
    privacy, privacy_error = load_default_privacy(home / "settings.toml")
    if privacy_error:
        log.error("%s", privacy_error)
    configs, config_errors = load_points(home / "points", privacy)
    for slug, error in config_errors.items():
        log.error("Точка %s пропущена: %s", slug, error)
    if not configs and not config_errors:
        log.error("В папке points/ нет ни одной точки. Как добавить точку, написано в docs/установка.md")

    alerts = Alerts(settings)
    alerts_task = asyncio.create_task(alerts.run(), name="alerts")

    summary = [f"🚀 Бот запущен. Работает точек: {len(configs)}"]
    summary += [f"• {config.name} ({config.slug})" for config in configs]
    summary += [f"🔴 Пропущена {slug}: {error}" for slug, error in config_errors.items()]
    if privacy_error:
        summary.append(f"⚠️ {privacy_error}")
    without_policy = [config.slug for config in configs if config.privacy is None]
    if without_policy:
        log.warning("Политика конфиденциальности не настроена: %s", ", ".join(without_policy))
        summary.append(f"⚠️ Не спрашивают согласие с политикой: {', '.join(without_policy)}")
    alerts.notify("\n".join(summary))

    stop = asyncio.Event()
    stopped_by: list[str] = []
    loop = asyncio.get_running_loop()
    reasons = {
        signal.SIGINT: "нажали Ctrl+C",
        signal.SIGTERM: "команда остановки от системы",
        signal.SIGHUP: "закрыли окно терминала",
    }

    def request_stop(reason: str) -> None:
        if not stopped_by:
            stopped_by.append(reason)
        stop.set()

    for sig, reason in reasons.items():
        loop.add_signal_handler(sig, request_stop, reason)

    beat = asyncio.create_task(heartbeat(settings, alerts, home), name="heartbeat")
    try:
        await run_points(configs, alerts, stop, home / "data")
    except BaseException as error:
        alerts.notify(f"🔴 Бот упал с ошибкой и остановлен: {describe_error(error)}")
        raise
    else:
        alerts.notify(f"⏹ Бот остановлен ({stopped_by[0] if stopped_by else 'причина неизвестна'})")
    finally:
        beat.cancel()
        alerts_task.cancel()
        await asyncio.gather(beat, alerts_task, return_exceptions=True)
        await alerts.close()
    log.info("Остановлено")
    return 0
