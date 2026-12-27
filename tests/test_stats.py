"""Статистика, недельная сводка, резервные копии и сигналы «жив»."""

import asyncio
import os
import socket
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from aiogram import Bot

from app.alerts import Alerts
from app.backup import backup_database, make_backup, remove_old_backups
from app.config import Settings
from app.db import MIGRATIONS, Database
from app.heartbeat import check_disk, notify_systemd
from app.maintenance import weekly_report_key
from app.marketing import MarketingConfig
from app.stats import compute_stats, format_report
from tests.helpers import CLIENT_ID, MANAGER_ID, STAFF_A, FakeSession, Harness, make_config, token

MINSK = ZoneInfo("Europe/Minsk")
STATS_ID = 701


def scenario(coro):
    return asyncio.run(coro)


def order(user=1, created=100, total=1000, status="done", accepted=None):
    return {"user_id": user, "created_at": created, "total": total, "status": status, "accepted_at": accepted}


def test_compute_stats_counts_each_outcome():
    orders = [
        order(1, 100, 1000, "done", accepted=160),
        order(1, 200, 500, "ready", accepted=260),
        order(2, 300, 700, "accepted", accepted=420),
        order(3, 400, 900, "no_show", accepted=430),
        order(4, 500, 100, "cancelled"),
        order(5, 600, 100, "declined"),
        order(6, 700, 100, "expired"),
        order(7, 800, 100, "undelivered"),  # персонал его не видел: это не заказ через бота
        order(8, 900, 100, "sending"),
    ]
    stats = compute_stats(orders, 0, 1000)
    assert stats.received == 7
    assert (stats.issued, stats.issued_sum) == (3, 2200)
    assert (stats.customers, stats.returned) == (2, 1)
    assert (stats.no_show, stats.no_show_sum) == (1, 900)
    assert (stats.cancelled, stats.declined, stats.expired) == (1, 1, 1)
    assert stats.avg_response_seconds == (60 + 60 + 120 + 30) // 4


def test_returning_customer_counts_earlier_period():
    """Клиент заказывал на прошлой неделе и пришёл на этой: это и есть «вернулся»."""
    orders = [order(1, 100), order(1, 2000), order(2, 2100), order(3, 150, status="no_show"), order(3, 2200)]
    stats = compute_stats(orders, 1000, 3000)
    assert (stats.customers, stats.returned) == (3, 1)
    assert compute_stats(orders, 0, 1000).returned == 0


def test_two_orders_in_one_period_means_returned():
    stats = compute_stats([order(1, 100), order(1, 200)], 0, 1000)
    assert (stats.customers, stats.returned) == (1, 1)


def test_period_boundaries():
    orders = [order(1, 99), order(2, 100), order(3, 199), order(4, 200)]
    assert compute_stats(orders, 100, 200).issued == 2


def test_report_text():
    stats = compute_stats([order(1, 100, 1250), order(1, 200, 1250), order(2, 300, 900, "no_show")], 0, 1000)
    text = format_report("Донер", "неделя", stats, stats)
    assert "«Донер»" in text and "Заказов через бота: 3" in text
    assert "Выдано: 2 на сумму 25,00 руб." in text and "Средний чек: 12,50 руб." in text
    assert "вернулись повторно: 1" in text and "не пришли: 1 (на 9,00 руб.)" in text
    assert "кроме отмеченных неявок" in text
    assert "отказала" not in text  # пустые строки отчёт не засоряют


def test_report_with_no_orders():
    assert "Средний чек: —" in format_report("Донер", "неделя", compute_stats([], 0, 10))


def test_stats_command_works_in_private_chat_only_for_stats_ids(tmp_path):
    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(manager_ids=(MANAGER_ID,), stats_ids=(STATS_ID,)),
        ).start()
        h.freeze_time()
        order_row = await h.place_order()
        await h.staff_tap(f"o:a:{order_row['id']}:10")

        # В чате сотрудников статистику больше не показываем.
        await h.staff_text("/stats")
        assert not any("Заказов через бота" in t for t in h.session.sent_to(STAFF_A))

        await h.text("/stats", chat_id=STATS_ID, user_id=STATS_ID)
        text = h.session.last_in(STATS_ID)
        assert "Заказов через бота: 1" in text and "2,10 руб." in text

        await h.text("/stats 30", chat_id=STATS_ID, user_id=STATS_ID)
        assert "Заказов через бота: 1" in h.session.last_in(STATS_ID)
        await h.text("/stats мусор", chat_id=STATS_ID, user_id=STATS_ID)
        assert "число дней" in h.session.last_in(STATS_ID)
        await h.text("/stats 99999", chat_id=STATS_ID, user_id=STATS_ID)
        assert "число дней" in h.session.last_in(STATS_ID)

        # Обычный клиент и доверенный менеджер по рассылкам, но не зритель статистики,
        # отчёт не получают.
        await h.text("/stats")
        assert "Заказов через бота" not in h.session.last_in(CLIENT_ID)
        await h.manager_text("/stats")
        assert "Заказов через бота" not in h.session.last_in(MANAGER_ID)
        await h.stop()

    scenario(run())


def test_weekly_report_is_sent_once_and_covers_last_week(tmp_path):
    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(manager_ids=(MANAGER_ID,), stats_ids=(STATS_ID,)),
        ).start()
        # Вторник 3 ноября: заказ попадёт в неделю 2–8 ноября.
        h.freeze_time(datetime(2026, 11, 3, 12, 0, tzinfo=MINSK).timestamp())
        order_row = await h.place_order()
        await h.staff_tap(f"o:a:{order_row['id']}:10")

        # Понедельник 9 ноября, 9:59: ещё рано.
        h.freeze_time(datetime(2026, 11, 9, 9, 59, tzinfo=MINSK).timestamp())
        await h.maintenance()
        assert not any("📊" in t for t in h.session.sent_to(STATS_ID))

        h.advance(minutes=2)
        await h.maintenance()
        await h.maintenance()
        reports = [t for t in h.session.sent_to(STATS_ID) if "📊" in t]
        assert len(reports) == 1
        assert "неделя 02.11–08.11" in reports[0] and "Заказов через бота: 1" in reports[0]
        # В чат сотрудников и менеджеру по рассылкам сводка не попадает.
        assert not any("📊" in t for t in h.session.sent_to(STAFF_A))
        assert not any("📊" in t for t in h.session.sent_to(MANAGER_ID))
        await h.stop()

    scenario(run())


def test_weekly_report_catches_up_after_downtime_and_after_restart(tmp_path):
    async def run():
        marketing = MarketingConfig(stats_ids=(STATS_ID,))
        h = await Harness(make_config(), tmp_path, marketing=marketing).start()
        h.freeze_time(datetime(2026, 11, 3, 12, 0, tzinfo=MINSK).timestamp())
        await h.place_order()
        await h.stop()

        # Бот не работал весь понедельник и запустился только в среду.
        after = await Harness(make_config(), tmp_path, marketing=marketing).start()
        after.freeze_time(datetime(2026, 11, 11, 8, 0, tzinfo=MINSK).timestamp())
        await after.maintenance()
        assert sum("📊" in t for t in after.session.sent_to(STATS_ID)) == 1
        await after.stop()

        # Перезапуск не присылает сводку второй раз.
        again = await Harness(make_config(), tmp_path, marketing=marketing).start()
        again.freeze_time(datetime(2026, 11, 11, 9, 0, tzinfo=MINSK).timestamp())
        await again.maintenance()
        assert not any("📊" in t for t in again.session.sent_to(STATS_ID))
        await again.stop()

    scenario(run())


def test_no_weekly_report_before_first_order(tmp_path):
    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(stats_ids=(STATS_ID,)),
        ).start()
        h.freeze_time(datetime(2026, 11, 9, 12, 0, tzinfo=MINSK).timestamp())
        await h.maintenance()
        assert not any("📊" in t for t in h.session.texts_in(STATS_ID))
        await h.stop()

    scenario(run())


def test_no_report_right_after_the_very_first_order(tmp_path):
    """Настоящий случай: после первого заказа новой точки сразу приходила сводка с нулями за прошлую неделю."""

    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(stats_ids=(STATS_ID,)),
        ).start()
        h.freeze_time(datetime(2026, 11, 11, 12, 0, tzinfo=MINSK).timestamp())
        await h.place_order()
        await h.maintenance()
        assert not any("📊" in t for t in h.session.sent_to(STATS_ID))

        # Следующая неделя уже с данными: сводка приходит.
        h.freeze_time(datetime(2026, 11, 16, 11, 0, tzinfo=MINSK).timestamp())
        await h.maintenance()
        reports = [t for t in h.session.sent_to(STATS_ID) if "📊" in t]
        assert len(reports) == 1 and "Заказов через бота: 1" in reports[0]
        await h.stop()

    scenario(run())


def test_quiet_week_after_start_is_still_reported(tmp_path):
    """Неделя без заказов у работающей точки — полезная новость для владельца."""

    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(stats_ids=(STATS_ID,)),
        ).start()
        h.freeze_time(datetime(2026, 11, 3, 12, 0, tzinfo=MINSK).timestamp())
        await h.place_order()
        h.freeze_time(datetime(2026, 11, 16, 11, 0, tzinfo=MINSK).timestamp())
        await h.maintenance()
        reports = [t for t in h.session.sent_to(STATS_ID) if "📊" in t]
        assert len(reports) == 1 and "неделя 09.11–15.11" in reports[0] and "Заказов через бота: 0" in reports[0]
        await h.stop()

    scenario(run())


def test_weekly_report_goes_to_every_stats_viewer(tmp_path):
    async def run():
        second = STATS_ID + 1
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(manager_ids=(MANAGER_ID,), stats_ids=(STATS_ID, second)),
        ).start()
        h.freeze_time(datetime(2026, 11, 3, 12, 0, tzinfo=MINSK).timestamp())
        await h.place_order()
        h.freeze_time(datetime(2026, 11, 9, 10, 1, tzinfo=MINSK).timestamp())
        await h.maintenance()

        for viewer in (STATS_ID, second):
            assert sum("📊" in t for t in h.session.sent_to(viewer)) == 1
        assert not any("📊" in t for t in h.session.sent_to(MANAGER_ID))
        assert not any("📊" in t for t in h.session.sent_to(STAFF_A))

        # Повторный проход никому не дублирует сводку.
        await h.maintenance()
        for viewer in (STATS_ID, second):
            assert sum("📊" in t for t in h.session.sent_to(viewer)) == 1
        await h.stop()

    scenario(run())


def test_weekly_report_does_not_retry_blocked_viewer(tmp_path):
    async def run():
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage

        attempts: list[int] = []

        def fail(method):
            if isinstance(method, SendMessage) and int(method.chat_id) == STATS_ID:
                attempts.append(method.chat_id)
                return TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")
            return None

        second = STATS_ID + 1
        h = await Harness(
            make_config(),
            tmp_path,
            session=FakeSession(fail=fail),
            marketing=MarketingConfig(stats_ids=(STATS_ID, second)),
        ).start()
        h.freeze_time(datetime(2026, 11, 3, 12, 0, tzinfo=MINSK).timestamp())
        await h.place_order()
        h.freeze_time(datetime(2026, 11, 9, 10, 1, tzinfo=MINSK).timestamp())
        await h.maintenance()

        assert attempts == [STATS_ID]
        assert sum("📊" in t for t in h.session.sent_to(second)) == 1
        assert await h.point.db.get_setting(weekly_report_key(STATS_ID)) == "2026-11-09"
        assert await h.point.db.get_setting(weekly_report_key(second)) == "2026-11-09"

        await h.maintenance()
        assert attempts == [STATS_ID]  # заблокированному повторно не шлём
        await h.stop()

    scenario(run())


def test_error_in_one_background_step_does_not_stop_others(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order_row = await h.place_order()
        original = h.point.db.get_setting

        async def broken(key):
            raise RuntimeError("сбой настроек")

        h.point.db.get_setting = broken
        h.advance(minutes=11)
        await h.maintenance()
        h.point.db.get_setting = original
        assert (await h.point.db.get_order(order_row["id"]))["status"] == "expired"
        assert any("фоновой задаче" in text for text in h.alerts._queue)
        await h.stop()

    scenario(run())


# --- Обновление базы ---


def test_old_database_is_upgraded_and_backed_up(tmp_path):
    """Настоящий случай: у первых тестовых ботов база первой версии с заказами."""

    async def run():
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(MIGRATIONS[0])
        conn.execute(
            "INSERT INTO orders (created_at, user_id, customer_name, items, total, minutes, status) "
            "VALUES (1, 1, 'Иван', '[]', 100, 15, 'new')"
        )
        conn.execute("PRAGMA user_version=1")
        conn.commit()
        conn.close()

        db = Database(path)
        await db.open()
        orders = await db.list_orders()
        assert orders[0]["status"] == "done"  # старый заказ не начнёт напоминать персоналу
        await db.close()
        assert (tmp_path / "old.before-v2.db").exists()

        check = sqlite3.connect(path)
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        check.close()

    scenario(run())


def test_newer_database_refuses_to_open(tmp_path):
    async def run():
        path = tmp_path / "new.db"
        conn = sqlite3.connect(path)
        conn.execute(f"PRAGMA user_version={len(MIGRATIONS) + 1}")
        conn.commit()
        conn.close()
        db = Database(path)
        try:
            await db.open()
        except RuntimeError as error:
            assert "новее программы" in str(error)
        else:
            raise AssertionError("база новее программы не должна открываться")

    scenario(run())


# --- Резервные копии ---


def make_home_with_orders(home: Path) -> Path:
    async def fill():
        db = Database(home / "data" / "alpha.db")
        await db.open()
        await db.create_order(1, "x", "Иван", [], 100, 15)
        await db.close()

    asyncio.run(fill())
    (home / "points" / "alpha").mkdir(parents=True)
    (home / "points" / "alpha" / "point.toml").write_text("token = 'секрет'", encoding="utf-8")
    (home / "settings.toml").write_text("alert_bot_token = 'секрет'", encoding="utf-8")
    return home


def test_backup_is_readable_and_complete(tmp_path):
    home = make_home_with_orders(tmp_path)
    folder, problems = make_backup(home)
    assert problems == []
    copy = sqlite3.connect(folder / "data" / "alpha.db")
    assert copy.execute("SELECT customer_name FROM orders").fetchall() == [("Иван",)]
    copy.close()
    assert (folder / "points" / "alpha" / "point.toml").exists()
    assert (folder / "settings.toml").exists()
    assert oct((home / "backups").stat().st_mode)[-3:] == "700"  # внутри токены


def test_backup_while_database_is_in_use(tmp_path):
    """Боты не останавливаются на время резервной копии, в том числе посреди записи."""

    async def run():
        db = Database(tmp_path / "live.db")
        await db.open()
        await db.create_order(1, "x", "Иван", [], 100, 15)

        conn = sqlite3.connect(tmp_path / "live.db")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE orders SET total = 999")  # чужая незавершённая запись
        backup_database(tmp_path / "live.db", tmp_path / "copy.db")
        conn.rollback()
        conn.close()
        await db.close()

        copy = sqlite3.connect(tmp_path / "copy.db")
        assert copy.execute("SELECT total FROM orders").fetchone()[0] == 100
        copy.close()

    scenario(run())


def test_restore_from_backup_works(tmp_path):
    home = make_home_with_orders(tmp_path)
    folder, _ = make_backup(home)

    async def run():
        for leftover in (home / "data").glob("alpha.db*"):
            leftover.unlink()
        (home / "data" / "alpha.db").write_bytes((folder / "data" / "alpha.db").read_bytes())
        db = Database(home / "data" / "alpha.db")
        await db.open()
        assert (await db.list_orders())[0]["customer_name"] == "Иван"
        await db.close()

    scenario(run())


def test_backup_works_in_folder_with_spaces_and_cyrillic(tmp_path):
    """У этого проекта в пути есть и пробелы, и кириллица."""
    home = tmp_path / "Основная папка" / "мой проект"
    home.mkdir(parents=True)
    make_home_with_orders(home)
    _, problems = make_backup(home)
    assert problems == []


def test_broken_database_is_reported_not_silently_copied(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "bad.db").write_text("это не база данных" * 1000)
    _, problems = make_backup(tmp_path)
    assert problems and "bad.db" in problems[0]


def test_old_backups_are_removed_others_kept(tmp_path):
    backups = tmp_path / "backups"
    for name in ("2026-10-01_0400", "2026-11-05_0400", "моя_папка"):
        (backups / name).mkdir(parents=True)
    remove_old_backups(backups, datetime(2026, 11, 7))
    assert sorted(path.name for path in backups.iterdir()) == ["2026-11-05_0400", "моя_папка"]


def test_making_a_backup_removes_old_ones(tmp_path):
    home = make_home_with_orders(tmp_path)
    old = home / "backups" / "2026-10-01_0400"
    old.mkdir(parents=True)
    folder, _ = make_backup(home, datetime(2026, 11, 7, 4, 0))
    assert folder.exists() and not old.exists()


def test_backup_command_with_send(tmp_path, monkeypatch):
    """Команда backup --send отправляет архив только с базами, без токенов."""
    from app import backup as backup_module

    home = make_home_with_orders(tmp_path)
    folder, _ = make_backup(home)
    session = FakeSession()
    monkeypatch.setattr(backup_module, "make_bot", lambda t: Bot(token=t, session=session))
    settings = Settings(alert_bot_token=token(9), dev_chat_id=1)
    assert asyncio.run(backup_module.send_backup(settings, folder)) is None

    from aiogram.methods import SendDocument

    sent = [m for m in session.requests if isinstance(m, SendDocument)]
    assert len(sent) == 1 and sent[0].chat_id == 1


# --- Сигналы «жив» ---


def test_notify_systemd_sends_to_socket(monkeypatch):
    # Путь к такому сокету ограничен примерно сотней символов, поэтому папка с коротким именем.
    with tempfile.TemporaryDirectory(dir="/tmp") as folder:
        path = str(Path(folder) / "n.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as server:
            server.bind(path)
            monkeypatch.setitem(os.environ, "NOTIFY_SOCKET", path)
            notify_systemd("WATCHDOG=1")
            assert server.recv(100) == b"WATCHDOG=1"


def test_notify_systemd_is_harmless_outside_systemd(monkeypatch):
    monkeypatch.delitem(os.environ, "NOTIFY_SOCKET", raising=False)
    notify_systemd("READY=1")
    monkeypatch.setitem(os.environ, "NOTIFY_SOCKET", "/нет/такого/сокета")
    notify_systemd("READY=1")  # ошибка отправки не должна ронять программу


def test_low_disk_alerts(tmp_path, monkeypatch):
    from collections import namedtuple

    from app import heartbeat as heartbeat_module

    usage = namedtuple("usage", "total used free")
    alerts = Alerts(Settings())
    monkeypatch.setattr(heartbeat_module.shutil, "disk_usage", lambda p: usage(0, 0, 100))
    seen = []
    alerts.notify = lambda text, key=None: seen.append(text)
    check_disk(tmp_path, alerts)
    assert seen and "На диске" in seen[0]
