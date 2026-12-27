"""Сегменты рассылок, marketing.toml и запоминание клиентов/сотрудников."""

import asyncio
import sqlite3

import pytest

from app.db import MIGRATIONS, Database
from app.marketing import (
    AUDIENCE_ALL,
    AUDIENCE_LOYAL,
    AUDIENCE_ORDERED,
    MarketingConfig,
    audience_ids,
    load_marketing_config,
)
from tests.helpers import CLIENT_ID, Harness, make_config


def scenario(coro):
    return asyncio.run(coro)


def test_marketing_config_reads_values_and_skips_duplicates(tmp_path):
    path = tmp_path / "marketing.toml"
    path.write_text(
        "manager_ids = [123, 123, 456]\n\n"
        "stats_ids = [789, 789]\n\n"
        "[loyalty]\n"
        "min_orders = 5\n"
        "within_days = 30\n"
        "min_total_rub = 60.5\n",
        encoding="utf-8",
    )
    config, error = load_marketing_config(path)
    assert error is None
    assert config.manager_ids == (123, 456)
    assert config.stats_ids == (789,)
    assert config.loyal_min_orders == 5
    assert config.loyal_within_days == 30
    assert config.loyal_min_total == 6050
    assert config.is_manager(123)
    assert not config.is_manager(124)
    assert config.is_stats_viewer(789)
    assert not config.is_manager(789)
    assert not config.is_stats_viewer(123)


def test_missing_marketing_config_is_valid_but_disables_broadcasts(tmp_path):
    config, error = load_marketing_config(tmp_path / "нет-файла.toml")
    assert error is None
    assert config.manager_ids == ()
    assert config.stats_ids == ()
    assert config.loyal_min_orders == 3
    assert config.loyal_within_days == 45
    assert config.loyal_min_total == 5000


@pytest.mark.parametrize(
    "text",
    [
        'manager_ids = ["@username"]',
        "manager_ids = [0]",
        "manager_ids = [True]",
        'stats_ids = ["@username"]',
        "stats_ids = [0]",
        "stats_ids = [True]",
        'manager_ids = [123]\nнеизвестное = 1',
        "manager_ids = [123]\n[loyalty]\nmin_orders = 0",
        "manager_ids = [123]\n[loyalty]\nwithin_days = 1.5",
        "manager_ids = [123]\n[loyalty]\nmin_total_rub = -50",
        "manager_ids = [123]\n[loyalty]\nнеизвестное = 1",
    ],
)
def test_broken_marketing_config_disables_broadcasts(tmp_path, text):
    path = tmp_path / "marketing.toml"
    path.write_text(text, encoding="utf-8")
    config, error = load_marketing_config(path)
    assert error
    assert config.manager_ids == ()
    assert config.stats_ids == ()


def test_audience_segments_and_loyalty_rules(tmp_path):
    async def run():
        db = Database(tmp_path / "audience.db")
        await db.open()
        now = 1_800_000_000
        day = 86400

        def order(user_id, status, total, days_ago):
            return (
                now - days_ago * day,
                user_id,
                f"u{user_id}",
                "Клиент",
                "[]",
                total,
                15,
                status,
            )

        rows = []
        # 101: три старых успешных заказа, небольшая сумма — лоялен по количеству.
        rows += [order(101, "done", 100, 200) for _ in range(3)]
        # 102: два заказа, последний недавно — лоялен по давности.
        rows += [order(102, "done", 100, 10), order(102, "done", 100, 100)]
        # 103: два старых заказа, но сумма больше 50 BYN — лоялен по сумме.
        rows += [order(103, "done", 3000, 60), order(103, "done", 3000, 61)]
        # 104: два старых заказа, и количества, и суммы не хватает.
        rows += [order(104, "done", 1500, 60), order(104, "done", 1500, 61)]
        # 105: одна неявка на большую сумму не должна сделать клиента лояльным.
        rows += [order(105, "done", 100, 200), order(105, "no_show", 5000, 1)]
        # 106: только отмены и отказы — заказывавшим не считается.
        rows += [order(106, "declined", 5000, 5), order(106, "cancelled", 5000, 4)]
        # 108 и 109: успешные заказы, но отписались/недоступны.
        rows += [order(108, "done", 5000, 5), order(109, "done", 5000, 5)]
        # 999: доверенный менеджер — получает рекламу как обычный клиент.
        rows += [order(999, "done", 5000, 5)]
        # 998: зритель статистики — тоже получает рекламу.
        rows += [order(998, "done", 5000, 5)]

        conn = sqlite3.connect(db.path)
        with conn:
            conn.executemany(
                "INSERT INTO orders "
                "(created_at, user_id, username, customer_name, items, total, minutes, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                rows,
            )
            conn.execute(
                "INSERT INTO customers (user_id, name, updated_at) VALUES (?, ?, ?)",
                (110, "Только имя", now),
            )
        conn.close()

        await db.remember_client(107, "u107", now)
        await db.marketing_opt_out(108, now)
        await db.marketing_unreachable(109, now)
        await db.remember_client(999, "manager", now)

        config = MarketingConfig(manager_ids=(999,), stats_ids=(998,))
        assert await audience_ids(db, AUDIENCE_ALL, config, now) == [
            101, 102, 103, 104, 105, 106, 107, 110, 998, 999,
        ]
        assert await audience_ids(db, AUDIENCE_ORDERED, config, now) == [
            101, 102, 103, 104, 105, 998, 999,
        ]
        assert await audience_ids(db, AUDIENCE_LOYAL, config, now) == [101, 102, 103, 998, 999]
        await db.close()

    scenario(run())


def test_v2_database_is_upgraded_and_backed_up_before_marketing_tables(tmp_path):
    async def run():
        path = tmp_path / "old.db"
        conn = sqlite3.connect(path)
        conn.executescript(MIGRATIONS[0])
        conn.executescript(MIGRATIONS[1])
        conn.execute("PRAGMA user_version=2")
        conn.commit()
        conn.close()

        db = Database(path)
        await db.open()
        await db.remember_client(1, "client", 100)
        await db.close()

        assert (tmp_path / "old.before-v3.db").exists()
        check = sqlite3.connect(path)
        assert check.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
        assert check.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0] == 1
        check.close()

    scenario(run())


def test_tracking_remembers_clients_and_staff(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.staff_text("/help")
        assert CLIENT_ID in await h.point.db.all_client_ids()
        staff = await h.point.db.staff_users_list()
        assert any(row["user_id"] == 500 for row in staff)
        await h.stop()

    scenario(run())


def test_tracking_failure_does_not_break_a_real_order(tmp_path):
    """Учёт для рекламы — необязательная вещь: его сбой не должен мешать заказу."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()

        async def broken(*args, **kwargs):
            raise RuntimeError("не удалось записать пользователя")

        h.point.db.remember_client = broken
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm")
        assert "отправлен" in h.session.last_screen()
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())
