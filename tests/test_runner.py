"""Изоляция точек: сбой одной не влияет на другие, а разработчик о нём узнаёт."""

import asyncio
import time

from aiogram import Bot
from aiogram.exceptions import (
    TelegramConflictError,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramUnauthorizedError,
)
from aiogram.exceptions import ClientDecodeError
from aiogram.methods import DeleteWebhook, GetChatMemberCount, GetMe, GetUpdates, SendMessage, SetMyCommands
from aiogram.types import CallbackQuery, Chat, Message, Update, User

from app.alerts import Alerts
from app.config import Settings
from app.db import Database
from app.runner import Timing, run_points
from tests.helpers import MENU_B, STAFF_A, STAFF_B, FakeSession, make_config, token

FAST = Timing(
    polling_timeout=0, watchdog_every=0.02, alert_after=0.15, restart_after=0.4, staff_check_every=0.1,
    retry_min=0.02, retry_max=0.1, stable_after=10, drain_timeout=2, maintenance_every=0.05,
)


class World:
    """Набор поддельных сессий: у каждого токена своя."""

    def __init__(self, tmp_path, configs, timing=FAST):
        self.tmp_path = tmp_path
        self.configs = configs
        self.timing = timing
        self.sessions: dict[str, FakeSession] = {}
        self.fail_by_token: dict[str, object] = {}
        self.created: dict[str, int] = {}
        self.alert_session = FakeSession()
        self.alerts = Alerts(
            Settings(alert_bot_token=token(99), dev_chat_id=1),
            bot_factory=lambda t: Bot(token=t, session=self.alert_session),
            batch_seconds=0,
            retry_seconds=0.01,
        )
        self.stop = asyncio.Event()

    def bot_factory(self, bot_token: str) -> Bot:
        self.created[bot_token] = self.created.get(bot_token, 0) + 1
        session = FakeSession(fail=lambda method: self._fail(bot_token, method))
        session.updates = self.sessions[bot_token].updates if bot_token in self.sessions else []
        self.sessions[bot_token] = session
        return Bot(token=bot_token, session=session)

    def _fail(self, bot_token, method):
        fail = self.fail_by_token.get(bot_token)
        return fail(method) if fail else None

    def polls(self, bot_token: str) -> int:
        return self.sessions[bot_token].polls if bot_token in self.sessions else 0

    def alert_texts(self) -> str:
        return "\n".join(self.alert_session.sent_to(1))

    async def run(self, seconds: float, during=None) -> None:
        alerts_task = asyncio.create_task(self.alerts.run())
        main = asyncio.create_task(
            run_points(self.configs, self.alerts, self.stop, self.tmp_path, self.bot_factory, self.timing)
        )
        if during:
            await during(self)
        else:
            await asyncio.sleep(seconds)
        await asyncio.sleep(0.02)
        self.stop.set()
        await asyncio.wait_for(main, 15)
        await asyncio.sleep(0.05)
        alerts_task.cancel()
        await asyncio.gather(alerts_task, return_exceptions=True)
        await self.alerts.close()


def two_points():
    return [
        make_config(),
        make_config(slug="b", number=2, staff=STAFF_B, name="Точка Б", menu=MENU_B),
    ]


def test_dead_token_stops_only_its_own_point(tmp_path):
    """Было: один неверный токен останавливал всех."""

    async def run():
        world = World(tmp_path, two_points())
        bad = token(2)
        world.fail_by_token[bad] = lambda m: TelegramUnauthorizedError(method=m, message="Unauthorized")
        await world.run(0.4)
        assert world.polls(token(1)) > 5
        assert world.polls(bad) == 0
        assert world.created[bad] >= 2  # упорно пробует подняться
        assert "Точка Б" in world.alert_texts() and "Unauthorized" in world.alert_texts()
        assert "Точка А" not in world.alert_texts()

    asyncio.run(run())


def test_broken_database_stops_only_its_own_point(tmp_path):
    async def run():
        (tmp_path / "b.db").write_text("это не база данных, а мусор" * 100)
        world = World(tmp_path, two_points())
        await world.run(0.3)
        assert world.polls(token(1)) > 5
        assert world.polls(token(2)) == 0
        assert "Точка Б" in world.alert_texts()

    asyncio.run(run())


def test_token_revoked_while_running_is_noticed_quickly(tmp_path):
    """Было: aiogram тихо повторял запросы вечно, а бот просто молчал."""

    async def run():
        world = World(tmp_path, two_points())
        bad = token(2)

        async def during(w):
            # Старт двух точек идёт параллельно и под нагрузкой может занять
            # чуть больше 0,1 с. Ждём событие, а не фиксированную паузу.
            deadline = time.monotonic() + 3
            while w.polls(bad) == 0 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert w.polls(bad) > 0, "точка Б не успела начать polling за 3 секунды"
            w.fail_by_token[bad] = lambda m: TelegramUnauthorizedError(method=m, message="Unauthorized")
            await asyncio.sleep(0.3)

        await world.run(0, during)
        assert "Точка Б" in world.alert_texts() and "токен" in world.alert_texts()
        assert world.polls(token(1)) > 10

    asyncio.run(run())


def test_point_recovers_by_itself_and_says_so(tmp_path):
    async def run():
        world = World(tmp_path, two_points())
        bad = token(2)
        world.fail_by_token[bad] = lambda m: TelegramUnauthorizedError(method=m, message="Unauthorized")

        async def during(w):
            await asyncio.sleep(0.2)
            assert w.polls(bad) == 0
            del w.fail_by_token[bad]  # владелец вернул рабочий токен
            await asyncio.sleep(0.4)
            assert w.polls(bad) > 0

        await world.run(0, during)
        assert "🟢 Точка Б" in world.alert_texts()

    asyncio.run(run())


def test_long_network_loss_alerts_once_then_recovers(tmp_path):
    async def run():
        world = World(tmp_path, [make_config()], Timing(
            polling_timeout=0, watchdog_every=0.02, alert_after=0.1, restart_after=100, staff_check_every=100,
            retry_min=0.02, retry_max=0.1, stable_after=10, drain_timeout=2, maintenance_every=0.05,
        ))
        good = token(1)

        def down(method):
            if isinstance(method, GetUpdates):
                return TelegramNetworkError(method=method, message="нет сети")

        async def during(w):
            await asyncio.sleep(0.1)
            w.fail_by_token[good] = down
            # aiogram после ошибки ждёт ~1 секунду перед повтором
            await asyncio.sleep(0.6)
            assert "не получает сообщения" in w.alert_texts()
            del w.fail_by_token[good]
            await asyncio.sleep(1.5)

        await world.run(0, during)
        assert world.alert_texts().count("🔴") == 1
        assert "🟢" in world.alert_texts()

    asyncio.run(run())


def test_two_running_copies_are_noticed(tmp_path):
    """Забыл выключить бота на ноутбуке после переезда на VPS: Telegram отдаёт сообщения только одной копии."""

    async def run():
        world = World(tmp_path, [make_config()], Timing(
            polling_timeout=0, watchdog_every=0.02, alert_after=0.1, restart_after=100, staff_check_every=100,
            retry_min=0.02, retry_max=0.1, stable_after=10, drain_timeout=2, maintenance_every=0.05,
        ))

        def conflict(method):
            if isinstance(method, GetUpdates):
                return TelegramConflictError(method=method, message="terminated by other getUpdates request")

        world.fail_by_token[token(1)] = conflict
        await world.run(0.5)
        assert "TelegramConflictError" in world.alert_texts()

    asyncio.run(run())


def test_hung_polling_is_restarted(tmp_path):
    async def run():
        world = World(tmp_path, [make_config()])

        def hang(method):
            if isinstance(method, GetUpdates):
                return TelegramNetworkError(method=method, message="таймаут")

        world.fail_by_token[token(1)] = hang
        await world.run(0.8)
        assert world.created[token(1)] >= 2

    asyncio.run(run())


def test_bot_removed_from_staff_chat_alerts_before_first_order(tmp_path):
    async def run():
        world = World(tmp_path, two_points())

        def kicked(method):
            if isinstance(method, GetChatMemberCount):
                return TelegramForbiddenError(method=method, message="Forbidden: bot was kicked")

        world.fail_by_token[token(2)] = kicked
        await world.run(0.3)
        assert "Точка Б" in world.alert_texts() and "не видит чат сотрудников" in world.alert_texts()
        assert world.polls(token(2)) > 0  # бот продолжает работать
        assert world.alert_texts().count("не видит чат сотрудников") == 1  # без повторов каждую проверку

    asyncio.run(run())


def test_optional_startup_steps_cannot_stop_the_bot(tmp_path):
    """Настоящий случай из разработки: необязательная проверка чата валила точку из-за формата ответа."""

    async def run():
        world = World(tmp_path, [make_config()])

        def broken_optional(method):
            if isinstance(method, GetChatMemberCount):
                return ClientDecodeError("Failed to deserialize object", ValueError("новый формат"), {})
            if isinstance(method, (SetMyCommands, DeleteWebhook)):
                return ClientDecodeError("Failed to deserialize object", ValueError("новый формат"), {})

        world.fail_by_token[token(1)] = broken_optional
        await world.run(0.3)
        assert world.created[token(1)] == 1  # бот не перезапускался
        assert world.polls(token(1)) > 5
        assert world.alert_texts() == ""

    asyncio.run(run())


def test_button_pressed_during_downtime_beats_the_auto_cancel_timer(tmp_path):
    """Сотрудник принял заказ, пока бот был выключен: заказ не должен отмениться при запуске."""

    async def run():
        db = Database(tmp_path / "a.db")
        await db.open()
        created = int(time.time()) - 15 * 60
        order_id = await db.create_order(777, "c", "Иван", [{"label": "Чай", "qty": 1}], 210, 30, now=created)
        await db.mark_delivered(order_id, 5, created)
        await db.close()

        world = World(tmp_path, [make_config()])
        pending = FakeSession()
        pending.updates = [
            Update(
                update_id=1,
                callback_query=CallbackQuery(
                    id="1", chat_instance="1", data=f"o:a:{order_id}:10",
                    from_user=User(id=500, is_bot=False, first_name="Петя"),
                    message=Message(
                        message_id=5, date=created, chat=Chat(id=STAFF_A, type="supergroup"), text="заказ",
                    ),
                ),
            )
        ]
        world.sessions[token(1)] = pending
        await world.run(0.4)

        check = Database(tmp_path / "a.db")
        await check.open()
        assert (await check.get_order(order_id))["status"] == "accepted"
        await check.close()

    asyncio.run(run())


def test_broadcast_sender_works_inside_point(tmp_path):
    """Отправитель рассылок должен запускаться вместе с точкой, а не только в тестах."""

    async def run():
        db = Database(tmp_path / "a.db")
        await db.open()
        await db.create_broadcast(
            created_at=int(time.time()),
            created_by=700,
            created_by_name="Менеджер",
            text="Реклама из фона",
            audience="all",
            audience_note="Все",
            user_ids=[777],
        )
        await db.close()

        world = World(tmp_path, [make_config()])
        await world.run(0.3)
        assert "Реклама из фона" in world.sessions[token(1)].sent_to(777)

    asyncio.run(run())


def test_pending_updates_are_not_dropped_on_start(tmp_path):
    """Было: drop_pending_updates=True выбрасывал всё, что пришло за время простоя."""

    async def run():
        world = World(tmp_path, [make_config()])
        await world.run(0.1)
        calls = [m for m in world.sessions[token(1)].requests if isinstance(m, DeleteWebhook)]
        assert calls and all(m.drop_pending_updates is False for m in calls)

    asyncio.run(run())


def test_startup_glitch_does_not_wake_the_developer(tmp_path):
    """Ноутбук загрузился раньше, чем поднялась сеть: одна неудача не повод для оповещения."""

    async def run():
        world = World(tmp_path, [make_config()])
        attempts = {"n": 0}

        def once(method):
            if isinstance(method, GetMe):
                attempts["n"] += 1
                if attempts["n"] == 1:
                    return TelegramNetworkError(method=method, message="сеть ещё не поднялась")

        world.fail_by_token[token(1)] = once
        await world.run(0.2)
        assert world.polls(token(1)) > 0
        assert world.alert_texts() == ""

    asyncio.run(run())


def test_stop_waits_for_order_in_progress(tmp_path):
    """При перезапуске клиент, нажавший «Подтвердить», не должен потерять заказ на полпути."""

    async def run():
        world = World(tmp_path, [make_config()])
        session_box = {}

        def slow_staff(method):
            return None

        world.fail_by_token[token(1)] = slow_staff

        async def during(w):
            await asyncio.sleep(0.05)
            session = w.sessions[token(1)]
            session_box["s"] = session
            original = session.make_request

            async def slow(bot, method, timeout=None):
                if isinstance(method, SendMessage):
                    await asyncio.sleep(0.2)
                return await original(bot, method, timeout)

            session.make_request = slow
            session.updates.append(
                Update(
                    update_id=1,
                    message=Message(
                        message_id=1, date=int(time.time()), chat=Chat(id=5, type="private"),
                        from_user=User(id=5, is_bot=False, first_name="К"), text="/start",
                    ),
                )
            )
            await asyncio.sleep(0.05)

        await world.run(0, during)
        session = session_box["s"]
        assert session.sent_to(5), "ответ клиенту ушёл до закрытия соединения"
        assert session.closed

    asyncio.run(run())


def test_alerts_wait_for_network_and_lose_nothing(tmp_path):
    async def run():
        session = FakeSession()
        alerts = Alerts(
            Settings(alert_bot_token=token(99), dev_chat_id=1),
            bot_factory=lambda t: Bot(token=t, session=session),
            batch_seconds=0,
            retry_seconds=0.01,
        )
        session.fail = lambda m: TelegramNetworkError(method=m, message="нет сети")
        task = asyncio.create_task(alerts.run())
        alerts.notify("первое")
        alerts.notify("второе")
        await asyncio.sleep(0.05)
        assert session.sent_to(1) == []

        session.fail = None
        await asyncio.sleep(0.05)
        assert session.sent_to(1) == ["первое\n\nвторое"]  # одним пакетом
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_alert_duplicates_are_suppressed_until_problem_is_resolved(tmp_path):
    async def run():
        alerts = Alerts(Settings())  # служебный бот не настроен: всё равно не падает
        alerts.notify("x", key="k")
        alerts.notify("x", key="k")
        assert alerts._last_sent.keys() == {"k"}
        alerts.forget("k")
        assert alerts._last_sent == {}
        assert await alerts.send_now("текст") is False
        await alerts.close()

    asyncio.run(run())


def test_alerts_mask_tokens_in_immediate_and_queued_messages():
    async def run():
        session = FakeSession()
        alerts = Alerts(
            Settings(alert_bot_token=token(99), dev_chat_id=1),
            bot_factory=lambda t: Bot(token=t, session=session),
            batch_seconds=0,
            retry_seconds=0.01,
        )
        secret = token(7)

        assert await alerts.send_now(f"сообщение в поддержку: {secret}")
        task = asyncio.create_task(alerts.run())
        alerts.notify(f"авария: {secret}")
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await alerts.close()

        sent = session.sent_to(1)
        assert len(sent) == 2
        assert all(secret not in text for text in sent)
        assert all("<ТОКЕН СКРЫТ>" in text for text in sent)

    asyncio.run(run())


def test_tokens_never_reach_the_log():
    import logging

    from app.logs import MaskingFormatter, mask_tokens

    secret = token(7)
    assert secret not in mask_tokens(f"https://api.telegram.org/bot{secret}/getMe failed")
    record = logging.LogRecord("x", logging.ERROR, __file__, 1, "ошибка %s", (secret,), None)
    assert secret not in MaskingFormatter("%(message)s").format(record)
