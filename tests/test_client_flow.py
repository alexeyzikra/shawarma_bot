"""Сценарий клиента на поддельном Telegram, включая все ошибки, найденные в старой версии."""

import asyncio
import json
import os
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNetworkError,
)
from aiogram.methods import SendMessage

from app.config import Limits
from tests.helpers import CLIENT_ID, MENU_A, MENU_B, STAFF_A, STAFF_B, FakeSession, Harness, make_config


def scenario(coro):
    return asyncio.run(coro)


def test_full_order_reaches_staff_and_database(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        assert "«Точка А»" in h.session.last_screen()
        await h.tap("cat:shaurma")
        await h.tap("dish:1")               # несколько размеров
        await h.tap("size:1:1")             # 450г, есть добавки
        await h.tap("extra:1:1:1")          # сыр
        await h.tap("extra:1:1:2")          # грибы
        await h.tap("extra:1:1:2")          # передумал насчёт грибов
        await h.tap("extras_done:1:1")
        await h.tap("cat:drinks")
        await h.tap("dish:3")
        await h.tap("cart")
        assert "С курицей (450г) + Сыр x1" in h.session.last_screen()
        assert "Итого: 16,60 руб." in h.session.last_screen()  # 12,50 + 2,00 + 2,10
        await h.tap("checkout")
        await h.text("Иван")
        await h.text("15")
        await h.tap("confirm")

        assert "отправлен" in h.session.last_screen()
        staff = h.session.sent_to(STAFF_A)
        assert len(staff) == 1 and "Иван" in staff[0] and "16,60 руб." in staff[0] and "№1" in staff[0]

        orders = await h.point.db.list_orders()
        assert len(orders) == 1 and orders[0]["total"] == 1660 and orders[0]["status"] == "new"
        assert orders[0]["staff_message_id"] is not None
        assert json.loads(orders[0]["items"])[0]["unit_price"] == 1450  # цена на момент заказа
        await h.stop()

    scenario(run())


def test_saved_name_is_offered_next_time(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm(name="  Иван   Петров ")
        await h.tap("confirm")
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "из прошлого заказа" in h.session.last_screen()
        await h.tap("use_saved_name")
        await h.text("10")
        assert "Имя: Иван Петров" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_double_tap_on_confirm_creates_one_order(tmp_path):
    """Было: 2 заказа и 2 сообщения персоналу."""

    async def run():
        h = await Harness(make_config(), tmp_path, FakeSession(latency=0.02)).start()
        await h.fill_cart_and_reach_confirm()
        await asyncio.gather(h.tap("confirm"), h.tap("confirm"), h.tap("confirm"))
        assert len(await h.point.db.list_orders()) == 1
        assert len(h.session.sent_to(STAFF_A)) == 1
        # Найдено в настоящем Telegram: второе нажатие показывало пугающее «экран неактуален».
        assert not any("неактуален" in text for text in h.session.answers())
        await h.stop()

    scenario(run())


def test_fast_plus_taps_are_not_lost(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path, FakeSession(latency=0.01)).start()
        await h.text("/start")
        await h.tap("dish:3")
        await asyncio.gather(*(h.tap("inc:3:0:") for _ in range(5)))
        await h.tap("cart")
        assert "x6" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_staff_chat_unreachable_client_is_told_the_truth(tmp_path):
    """Было: заказ сохранён, клиент без ответа, повторное нажатие даёт ещё один заказ."""

    async def run():
        broken = {"on": True}

        def fail(method):
            if broken["on"] and isinstance(method, SendMessage) and method.chat_id == STAFF_A:
                return TelegramForbiddenError(method=method, message="Forbidden: bot was kicked")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm")

        screen = h.session.last_screen()
        assert "Не получилось передать" in screen and "отправлен" not in screen
        orders = await h.point.db.list_orders()
        assert [o["status"] for o in orders] == ["undelivered"]
        assert len(h.alerts._queue) == 1 and "не дошёл" in h.alerts._queue[0]

        # Починили чат: тот же экран позволяет повторить, корзина на месте.
        broken["on"] = False
        await h.tap("confirm")
        assert "отправлен" in h.session.last_screen()
        assert [o["status"] for o in await h.point.db.list_orders()] == ["undelivered", "new"]
        assert len(h.session.sent_to(STAFF_A)) == 1
        await h.stop()

    scenario(run())


def test_short_network_failure_is_retried(tmp_path):
    async def run():
        attempts = {"n": 0}

        def fail(method):
            if isinstance(method, SendMessage) and method.chat_id == STAFF_A:
                attempts["n"] += 1
                if attempts["n"] == 1:
                    return TelegramNetworkError(method=method, message="connection reset")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm")
        assert "отправлен" in h.session.last_screen()
        assert len(h.session.sent_to(STAFF_A)) == 1
        await h.stop()

    scenario(run())


@pytest.mark.parametrize("bad", ["99999999999999", "²", "٣", "0", "121", "100000", "-5", "12.5", "abc", ""])
def test_bad_minutes_get_a_reply_not_a_crash(tmp_path, bad):
    """Было: падение и молчание на первых двух значениях, 100000 минут принималось."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm(minutes=bad or "abc")
        assert "число минут от 1 до 120" in h.session.last_screen()
        assert await h.dispatcher.storage.get_state(_key(h)) == "OrderStates:waiting_minutes"
        assert list(h.alerts._queue) == []  # это ввод клиента, а не сбой
        await h.stop()

    scenario(run())


def _key(h):
    from aiogram.fsm.storage.base import StorageKey

    return StorageKey(bot_id=h.bot.id, chat_id=CLIENT_ID, user_id=CLIENT_ID)


@pytest.mark.parametrize("name", ["", "   ", "/команда", "я" * 41])
def test_bad_names_are_rejected(tmp_path, name):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        await h.text(name)
        assert "имя" in h.session.last_screen().lower()
        assert await h.dispatcher.storage.get_state(_key(h)) == "OrderStates:waiting_name"
        await h.stop()

    scenario(run())


def test_special_characters_in_name_reach_staff_as_plain_text(tmp_path):
    """Было: «<» при включённом HTML ломал отправку заказа персоналу."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm(name='Вася <3 <a href="x">')
        await h.tap("confirm")
        assert h.bot.default.parse_mode is None
        assert '<a href="x">' in h.session.sent_to(STAFF_A)[0]
        await h.stop()

    scenario(run())


@pytest.mark.parametrize(
    "data",
    [
        "dish:999", "dish:abc", "dish:", "cat:нет_такой", "size:1:99", "size:999:0", "size:1",
        "extra:1:0:99", "extra:999:0:1", "extra:x", "extras_done:999:0", "extras_done:1:99",
    ],
)
def test_old_buttons_do_not_break_anything(tmp_path, data):
    """Было: KeyError и молчание. Такие кнопки появятся после любой правки меню."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap(data)
        assert "Меню обновилось" in h.session.last_screen()
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


@pytest.mark.parametrize("data", ["inc:999:0:", "dec:999:0:", "remove:999:0:", "inc:мусор"])
def test_old_cart_buttons_do_not_add_positions(tmp_path, data):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap(data)
        assert "Корзина пуста" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_extras_screen_of_another_dish_does_not_mix(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap("size:1:0")            # экран добавок С курицей 350г
        await h.tap("extra:1:0:1")         # сыр
        await h.tap("dish:2")              # открыл Терияки
        await h.tap("extras_done:1:0")     # и вернулся к старому экрану
        await h.tap("cart")
        assert "С курицей (350г) x1" in h.session.last_screen()
        assert "Сыр" not in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_client_sees_only_extras_of_dish_category(tmp_path):
    from tests.test_config import MENU_SPLIT_EXTRAS

    async def run():
        h = await Harness(make_config(menu=MENU_SPLIT_EXTRAS), tmp_path).start()
        await h.tap("dish:2")                      # блин с курицей: размер один, сразу экран добавок
        buttons = h.session.buttons_text(CLIENT_ID)
        assert any("Грибы (+1,30" in b for b in buttons)
        assert not any("Сыр" in b or "1,80" in b for b in buttons)
        await h.tap("extra:2:0:2")                 # подделанная кнопка: грибы от шаурмы
        await h.tap("extra:2:0:3")
        await h.tap("extras_done:2:0")
        await h.tap("cart")
        screen = h.session.last_screen()
        assert "С курицей + Грибы x1 — 9,80 руб." in screen
        await h.tap("dish:4")                      # к напиткам добавок нет: сразу в корзину
        assert any("Добавлено" in text for text in h.session.answers())
        await h.stop()

    scenario(run())


def test_bot_always_answers_free_text(tmp_path):
    """Было: на обычный текст бот молчал."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("привет")
        assert "/start" in h.session.last_screen()
        await h.fill_cart_and_reach_confirm()
        await h.text("а можно без лука?")
        assert "кнопку" in h.session.last_screen()
        await h.tap("неизвестная_кнопка")
        await h.stop()

    scenario(run())


def test_stale_confirm_asks_again_and_does_not_loop(tmp_path):
    """Клиент нажал «Подтвердить», пока бот был выключен: через час заказ уже не нужен."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm", age=3600)
        assert await h.point.db.list_orders() == []
        assert "Проверьте заказ" in h.session.last_screen()
        # Новый экран свежий, поэтому подтверждение проходит, а не повторяется бесконечно.
        await h.tap("confirm", age=0)
        assert len(await h.point.db.list_orders()) == 1
        await h.stop()

    scenario(run())


def test_confirm_does_not_accept_a_different_sum(tmp_path):
    """Клиент подтверждает то, что видел: состав мог измениться с другого экрана."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("inc:3:0:")  # кнопка в старом сообщении с корзиной
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        await h.tap("confirm")
        assert len(await h.point.db.list_orders()) == 1
        await h.stop()

    scenario(run())


def test_cart_and_step_survive_restart(tmp_path):
    """Было: корзины хранились в памяти и пропадали при каждом перезапуске."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.stop()

        after = await Harness(make_config(), tmp_path).start()
        await after.tap("confirm")
        assert "отправлен" in after.session.last_screen()
        assert len(await after.point.db.list_orders()) == 1
        await after.stop()

    scenario(run())


def test_removed_dish_disappears_from_cart_after_restart(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.tap("dish:2")
        await h.tap("extras_done:2:0")
        await h.tap("dish:3")
        await h.stop()

        smaller = {**MENU_A, "dish": [d for d in MENU_A["dish"] if d["id"] != 2]}
        after = await Harness(make_config(menu=smaller), tmp_path).start()
        await after.tap("cart")
        assert "Терияки" not in after.session.last_screen()
        assert "Чай" in after.session.last_screen()
        await after.stop()

    scenario(run())


def test_price_change_is_shown_before_confirm(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.stop()

        dishes = [
            {**d, "sizes": [{"label": "", "price": 9.0}]} if d["id"] == 3 else d
            for d in MENU_A["dish"]
        ]
        after = await Harness(make_config(menu={**MENU_A, "dish": dishes}), tmp_path).start()
        await after.tap("confirm")
        assert await after.point.db.list_orders() == []
        assert "9,00 руб." in after.session.last_screen()
        await after.tap("confirm")
        assert (await after.point.db.list_orders())[0]["total"] == 900
        await after.stop()

    scenario(run())


def test_client_flow_is_ignored_in_group_chats(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start", chat_id=STAFF_A, chat_type="supergroup")
        await h.text("обычная болтовня персонала", chat_id=STAFF_A, chat_type="supergroup")
        await h.tap("cart", chat_id=STAFF_A, chat_type="supergroup")
        assert h.session.texts_in(STAFF_A) == [] and h.session.answers() == []
        await h.stop()

    scenario(run())


def test_two_points_share_nothing(tmp_path):
    """Один и тот же клиент в двух точках: корзины, имена, заказы и чаты раздельны."""

    async def run():
        a = await Harness(make_config(), tmp_path).start()
        b = await Harness(
            make_config(slug="b", number=2, staff=STAFF_B, name="Точка Б", menu=MENU_B), tmp_path
        ).start()

        await a.fill_cart_and_reach_confirm(name="Иван из А")
        await a.tap("confirm")

        await b.text("/start")
        assert "«Точка Б»" in b.session.last_screen()
        await b.tap("cart")
        assert "Корзина пуста" in b.session.last_screen()
        await b.tap("dish:1")
        await b.tap("checkout")
        assert "из прошлого заказа" not in b.session.last_screen()  # имя из точки А здесь неизвестно
        await b.text("Иван из Б")
        await b.text("20")
        await b.tap("confirm")

        orders_a = await a.point.db.list_orders()
        orders_b = await b.point.db.list_orders()
        assert [o["customer_name"] for o in orders_a] == ["Иван из А"]
        assert [o["customer_name"] for o in orders_b] == ["Иван из Б"]
        assert a.session.sent_to(STAFF_B) == [] and b.session.sent_to(STAFF_A) == []
        assert "Чай" in a.session.sent_to(STAFF_A)[0] and "Чизбургер" in b.session.sent_to(STAFF_B)[0]
        assert a.point.db.path != b.point.db.path
        await a.stop()
        await b.stop()

    scenario(run())


def test_handler_crash_is_contained(tmp_path):
    """Ошибка в коде: клиент получает ответ, разработчик — оповещение, бот работает дальше."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()

        original = h.point.db.create_order

        async def broken(**kwargs):
            raise RuntimeError("секретная ошибка базы")

        h.point.db.create_order = broken
        await h.tap("confirm")
        assert "Что-то пошло не так" in h.session.last_screen()
        assert "секретная" not in h.session.last_screen()  # клиенту детали не показываем
        assert "RuntimeError" in h.alerts._queue[0]

        h.point.db.create_order = original
        await h.tap("confirm")
        assert "отправлен" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_repeated_errors_alert_only_once(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()

        async def broken(**kwargs):
            raise RuntimeError("сбой")

        h.point.db.create_order = broken
        for _ in range(5):
            await h.tap("confirm")
        assert len(h.alerts._queue) == 1
        await h.stop()

    scenario(run())


def test_client_who_blocked_the_bot_is_not_an_incident(tmp_path):
    async def run():
        def fail(method):
            if isinstance(method, SendMessage) and method.chat_id == CLIENT_ID:
                return TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.text("/start")
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


def test_expired_button_press_still_does_the_work(tmp_path):
    """После простоя Telegram отвергает ответ на старое нажатие, но заказ из-за этого теряться не должен."""
    from aiogram.methods import AnswerCallbackQuery

    async def run():
        def fail(method):
            if isinstance(method, AnswerCallbackQuery):
                return TelegramBadRequest(method=method, message="Bad Request: query is too old")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm")
        assert len(await h.point.db.list_orders()) == 1
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


def test_uneditable_message_falls_back_to_new_message(tmp_path):
    from aiogram.methods import EditMessageText

    async def run():
        def fail(method):
            if isinstance(method, EditMessageText):
                return TelegramBadRequest(method=method, message="Bad Request: message can't be edited")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.tap("categories")
        assert h.session.sent_to(CLIENT_ID) == ["Выберите категорию:"]
        await h.stop()

    scenario(run())


def test_chat_migration_is_handled_and_remembered(tmp_path):
    """Группа стала супергруппой и сменила id. Было: заказы перестали бы доходить."""
    new_id = -100999

    async def run():
        def fail(method):
            if isinstance(method, SendMessage) and method.chat_id == STAFF_A:
                return TelegramMigrateToChat(method=method, message="migrated", migrate_to_chat_id=new_id)

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm()
        await h.tap("confirm")
        assert "отправлен" in h.session.last_screen()
        assert len(h.session.sent_to(new_id)) == 1
        assert "сменил id" in h.alerts._queue[0]
        await h.stop()

        # После перезапуска бот сразу пишет в новый чат.
        roomy = Limits(max_active_orders=5)
        after = await Harness(make_config(limits=roomy), tmp_path).start()
        await after.fill_cart_and_reach_confirm()
        await after.tap("confirm")
        assert len(after.session.sent_to(new_id)) == 1 and after.session.sent_to(STAFF_A) == []
        await after.stop()

        # А если в конфиге указан другой чат, старая подмена не действует.
        other = await Harness(make_config(staff=-5555, limits=roomy), tmp_path).start()
        await other.fill_cart_and_reach_confirm()
        await other.tap("confirm")
        assert len(other.session.sent_to(-5555)) == 1
        await other.stop()

    scenario(run())


def test_support_goes_to_developer_through_service_bot(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap("support")
        await h.text("всё сломалось <b>")
        assert "отправлено" in h.session.last_screen()
        reports = h.alert_session.sent_to(1)
        assert len(reports) == 1 and "всё сломалось <b>" in reports[0] and "Точка А" in reports[0]
        assert h.session.sent_to(1) == []  # бот точки разработчику не пишет
        await h.stop()

    scenario(run())


def test_support_failure_is_honest(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.alert_session.fail = lambda method: TelegramForbiddenError(method=method, message="Forbidden")
        await h.text("/support")
        await h.text("помогите")
        assert "Не получилось" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_time_shown_is_point_time_not_server_time(tmp_path):
    """Было: на VPS по UTC клиент увидел бы время на 3 часа раньше."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm(minutes="30")
        expected = (datetime.now(ZoneInfo("Europe/Minsk")) + timedelta(minutes=30)).strftime("%H:%M")
        assert f"(в {expected})" in h.session.last_screen()
        await h.stop()

    old = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()
    try:
        scenario(run())
    finally:
        if old is None:
            del os.environ["TZ"]
        else:
            os.environ["TZ"] = old
        time.tzset()
