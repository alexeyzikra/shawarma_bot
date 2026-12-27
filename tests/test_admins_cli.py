"""Команда app admins: показывает numeric ID без обращения к настоящему Telegram."""

import asyncio
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetChatAdministrators

from app import __main__ as cli
from app.db import Database
from tests.helpers import STAFF_A, make_config


class AdminsSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.chat_ids = []

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    async def make_request(self, bot, method, timeout=None):
        assert isinstance(method, GetChatAdministrators), method
        self.chat_ids.append(method.chat_id)
        return [
            SimpleNamespace(
                status="creator",
                user=SimpleNamespace(
                    id=111, is_bot=False, full_name="Владелец Точки", username="owner"
                ),
            ),
            SimpleNamespace(
                status="administrator",
                user=SimpleNamespace(
                    id=222, is_bot=True, full_name="Бот точки", username="point_bot"
                ),
            ),
        ]


def test_admins_shows_humans_and_known_staff_without_bots(tmp_path, monkeypatch, capsys):
    async def run():
        db = Database(tmp_path / "data" / "demo.db")
        await db.open()
        await db.remember_staff(500, "petya", "Петя", 1_800_000_000)
        await db.set_setting(f"migrated_chat:{STAFF_A}", "-100500")
        await db.close()

    asyncio.run(run())

    session = AdminsSession()
    config = make_config(slug="demo", staff=STAFF_A)
    monkeypatch.setattr(cli, "base_dir", lambda: tmp_path)
    monkeypatch.setattr(cli, "load_points", lambda path: ([config], {}))
    monkeypatch.setattr(cli, "make_bot", lambda token: Bot(token=token, session=session))

    assert asyncio.run(cli.command_admins("demo")) == 0
    output = capsys.readouterr().out
    assert session.chat_ids == [-100500]
    assert "id=111 — Владелец Точки @owner (создатель)" in output
    assert "id=222" not in output  # сам бот в список менеджеров не попадает
    assert "id=500 — Петя @petya" in output
    assert "manager_ids" in output
    assert "stats_ids" in output


def test_admins_reports_unknown_point(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "base_dir", lambda: tmp_path)
    assert asyncio.run(cli.command_admins("нет_такой")) == 1
    assert "Нет такой работающей точки" in capsys.readouterr().out
