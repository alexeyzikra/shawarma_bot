"""Защита от спама: лимиты поддержки, создания и отмены заказов."""

import asyncio
import sqlite3

from aiogram import Bot

from app.alerts import Alerts
from app.config import Limits, Settings
from app.db import MIGRATIONS, Database
from app.ratelimit import ORDER_CREATE
from tests.helpers import CLIENT_ID, STAFF_A, STAFF_B, FakeSession, Harness, make_config, token


def scenario(coro):
    return asyncio.run(coro)


async def send_support(h, text: str, chat_id: int = CLIENT_ID, user_id: int = CLIENT_ID) -> None:
    await h.tap("support", chat_id=chat_id, user_id=user_id)
    await h.text(text, chat_id=chat_id, user_id=user_id)


# --- Поддержка ---


def test_support_limit_is_per_user_and_survives_restart(tmp_path):
    async def run():
        limits = Limits(support_limit=2, support_window_minutes=30)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        h.freeze_time(1_800_000_000)

        await send_support(h, "первое обращение")
        await send_support(h, "второе обращение")
        assert len(h.alert_session.sent_to(1)) == 2

        await send_support(h, "третье обращение")
        assert "Слишком часто" in h.session.last_screen()
        assert len(h.alert_session.sent_to(1)) == 2  # в чат разработчика ничего не ушло
        await h.stop()

        # Перезапуск не обнуляет счётчик: он хранится в базе точки.
        after = await Harness(make_config(limits=limits), tmp_path).start()
        after.freeze_time(1_800_000_000)
        await send_support(after, "после перезапуска")
        assert "Слишком часто" in after.session.last_screen()
        assert after.alert_session.sent_to(1) == []

        # Через окно клиент снова может написать.
        after.advance(minutes=31)
        await send_support(after, "теперь можно")
        assert len(after.alert_session.sent_to(1)) == 1
        await after.stop()

    scenario(run())


def test_support_global_limit_protects_chat_and_does_not_touch_alerts(tmp_path):
    async def run():
        session = FakeSession()
        settings = Settings(
            alert_bot_token=token(99),
            dev_chat_id=1,
            support_global_limit=2,
            support_global_window_minutes=10,
        )
        alerts = Alerts(
            settings,
            bot_factory=lambda t: Bot(token=t, session=session),
            batch_seconds=0,
        )
        a = await Harness(
            make_config(limits=Limits(support_limit=1, support_window_minutes=30)),
            tmp_path,
            alerts=alerts,
        ).start()
        b = await Harness(
            make_config(slug="b", number=2, staff=STAFF_B, name="Точка Б"), tmp_path, alerts=alerts
        ).start()
        a.freeze_time(1_800_000_000)
        b.freeze_time(1_800_000_000)

        # Разные аккаунты и разные точки пишут в один чат разработчика.
        await send_support(a, "первое", chat_id=801, user_id=801)
        await send_support(b, "второе", chat_id=802, user_id=802)
        reports = [text for text in session.sent_to(1) if "🆘" in text]
        assert len(reports) == 2

        await send_support(a, "третье", chat_id=803, user_id=803)
        assert "слишком много" in a.session.last_in(803).lower()
        assert len([text for text in session.sent_to(1) if "🆘" in text]) == 2

        # Аварийное оповещение идёт отдельной очередью и доходит.
        alerts.notify("🔴 проверка аварии")
        task = asyncio.create_task(alerts.run())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert any("проверка аварии" in text for text in session.sent_to(1))

        # Окно прошло — поддержка снова работает. Отказ по общему лимиту не
        # израсходовал личный лимит этого клиента (support_limit=1).
        a.advance(minutes=11)
        b.advance(minutes=11)
        await send_support(a, "четвёртое", chat_id=803, user_id=803)
        assert "отправлено" in a.session.last_in(803)
        assert len([text for text in session.sent_to(1) if "🆘" in text]) == 3

        await a.stop()
        await b.stop()
        await alerts.close()

    scenario(run())


# --- Заказы ---


def test_order_cycle_is_limited_and_cancel_does_not_reset_create_counter(tmp_path):
    async def run():
        limits = Limits(max_active_orders=5, order_create_limit=3, order_cancel_limit=10)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        h.freeze_time(1_800_000_000)

        # Одна обычная отмена не должна блокировать: три создания в окне разрешены.
        for _ in range(3):
            order = await h.place_order()
            await h.tap(f"co:c:{order['id']}")
            assert (await h.point.db.get_order(order["id"]))["status"] == "cancelled"

        # Отмены не сбросили счётчик созданий: четвёртый заказ уже нельзя.
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "Слишком часто оформляете заказы" in h.session.last_screen()
        assert len(await h.point.db.list_orders()) == 3

        # Скользящее окно прошло — снова можно.
        h.advance(minutes=31)
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "Как вас зовут" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_repeated_cancellations_are_limited_but_one_is_fine(tmp_path):
    async def run():
        limits = Limits(max_active_orders=5, order_create_limit=20, order_cancel_limit=2)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        h.freeze_time(1_800_000_000)

        for _ in range(2):
            order = await h.place_order()
            await h.tap(f"co:c:{order['id']}")
            assert (await h.point.db.get_order(order["id"]))["status"] == "cancelled"

        third = await h.place_order()
        await h.tap(f"co:c:{third['id']}")
        assert "Слишком часто отменяете заказы" in h.session.last_screen()
        assert (await h.point.db.get_order(third["id"]))["status"] == "new"
        assert not any(
            f"№{third['id']}" in text and "Клиент отменил" in text
            for text in h.session.sent_to(STAFF_A)
        )

        # Отмена не сработала только на время окна.
        h.advance(minutes=31)
        await h.tap(f"co:c:{third['id']}")
        assert (await h.point.db.get_order(third["id"]))["status"] == "cancelled"
        await h.stop()

    scenario(run())


def test_rate_limits_are_isolated_per_point(tmp_path):
    async def run():
        limits = Limits(max_active_orders=5, order_create_limit=1, order_cancel_limit=10, support_limit=1)
        a = await Harness(make_config(limits=limits), tmp_path).start()
        b = await Harness(
            make_config(slug="b", number=2, staff=STAFF_B, name="Точка Б", limits=limits), tmp_path
        ).start()
        a.freeze_time(1_800_000_000)
        b.freeze_time(1_800_000_000)

        await a.place_order()
        await a.text("/start")
        await a.tap("dish:3")
        await a.tap("checkout")
        assert "Слишком часто" in a.session.last_screen()

        # Та же база клиента, но другая точка: её лимиты не тронуты.
        await b.place_order()
        assert "отправлен" in b.session.last_screen()

        await send_support(a, "вопрос в А")
        await send_support(b, "вопрос в Б")
        assert len(a.alert_session.sent_to(1)) == 1
        assert len(b.alert_session.sent_to(1)) == 1
        await a.stop()
        await b.stop()

    scenario(run())


def test_rate_hit_is_atomic_under_concurrent_calls(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        results = await asyncio.gather(
            *(h.point.db.rate_hit(CLIENT_ID, ORDER_CREATE, 3, 1_800_000_000, 60) for _ in range(10))
        )
        assert sum(1 for allowed, _ in results if allowed) == 3
        await h.stop()

    scenario(run())


# --- Обновление базы ---


def test_v3_database_is_upgraded_with_rate_events(tmp_path):
    async def run():
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        for script in MIGRATIONS[:3]:
            conn.executescript(script)
        conn.execute("PRAGMA user_version=3")
        conn.commit()
        conn.close()

        db = Database(path)
        await db.open()
        assert await db.rate_check(1, ORDER_CREATE, 1, 100, 60) == (True, 0)
        await db.close()

        assert (tmp_path / "old.before-v4.db").exists()
        check = sqlite3.connect(path)
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert check.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'rate_events'"
        ).fetchone()[0] == 1
        check.close()

    scenario(run())


def test_old_rate_events_are_cleaned_by_maintenance(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time(1_800_000_000)
        now = h.point.timestamp()
        old = now - 8 * 24 * 3600
        await h.point.db.rate_hit(CLIENT_ID, ORDER_CREATE, 100, old, 60)
        await h.point.db.rate_hit(CLIENT_ID, ORDER_CREATE, 100, now, 60)

        await h.maintenance()
        await h.stop()

        check = sqlite3.connect(h.point.db.path)
        events = check.execute("SELECT at FROM rate_events ORDER BY at").fetchall()
        check.close()
        assert events == [(now,)]

    scenario(run())


def test_rate_event_retention_never_shorter_than_configured_window(tmp_path):
    async def run():
        limits = Limits(order_create_limit=100, order_create_window_minutes=30 * 24 * 60)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        h.freeze_time(1_800_000_000)
        now = h.point.timestamp()
        old = now - 8 * 24 * 3600
        await h.point.db.rate_hit(CLIENT_ID, ORDER_CREATE, 100, old, 60)

        await h.maintenance()
        await h.stop()

        check = sqlite3.connect(h.point.db.path)
        events = check.execute("SELECT at FROM rate_events ORDER BY at").fetchall()
        check.close()
        assert events == [(old,)]  # окно 30 дней, поэтому 8-дневное событие ещё нужно

    scenario(run())
