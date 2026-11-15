"""Стоп-лист: персонал отмечает, что закончилось, а клиент не может это заказать."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from tests.helpers import STAFF_A, Harness, make_config


def scenario(coro):
    return asyncio.run(coro)


async def staff_command(h, text):
    await h.text(text, chat_id=STAFF_A, chat_type="supergroup", user_id=500)


def test_staff_opens_stop_list_and_toggles_a_dish(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await staff_command(h, "/stop")
        assert "Сейчас в стоп-листе" in h.session.last_in(STAFF_A)
        assert "st:c:drinks" in h.session.last_keyboard(STAFF_A)

        await h.staff_tap("st:c:drinks")
        assert "✅ Чай" in h.session.buttons_text(STAFF_A)
        await h.staff_tap("st:d:3")
        assert "🚫 Чай" in h.session.buttons_text(STAFF_A)
        assert await h.point.db.stopped_items() == {"dish:3"}

        await h.staff_tap("st:d:3")
        assert "✅ Чай" in h.session.buttons_text(STAFF_A)
        assert await h.point.db.stopped_items() == set()
        await h.stop()

    scenario(run())


def test_client_sees_stopped_dish_and_cannot_order_it(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:d:3")
        await h.tap("cat:drinks")
        assert "🚫 Чай — нет в наличии" in h.session.buttons_text(777)
        await h.tap("dish:3")
        await h.tap("cart")
        assert "Корзина пуста" in h.session.last_screen()
        assert any("нет в наличии" in text for text in h.session.answers())
        await h.stop()

    scenario(run())


def test_stop_only_one_size(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:d:1")                     # у блюда два размера: открывается их список
        assert "какие размеры" in h.session.last_in(STAFF_A)
        await h.staff_tap("st:s:1:0")                   # нет 350г
        assert await h.point.db.stopped_items() == {"size:1:0"}

        await h.tap("dish:1")
        buttons = h.session.buttons_text(777)
        assert "🚫 350г — нет в наличии" in buttons and any(b.startswith("450г") for b in buttons)
        await h.tap("size:1:0")
        assert any("нет в наличии" in text for text in h.session.answers())
        await h.tap("size:1:1")
        assert "Выберите добавки" in h.session.last_screen()

        # Отдельно в категории блюдо показывается доступным: другой размер есть.
        await h.staff_tap("st:c:shaurma")
        assert "⚠️ С курицей" in h.session.buttons_text(STAFF_A)
        await h.stop()

    scenario(run())


def test_stop_all_sizes_and_return_one(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:a:1")
        assert await h.point.db.stopped_items() == {"dish:1"}
        await h.tap("cat:shaurma")
        assert "🚫 С курицей — нет в наличии" in h.session.buttons_text(777)

        await h.staff_tap("st:s:1:1")  # снова появился только 450г
        assert await h.point.db.stopped_items() == {"size:1:0"}

        await h.staff_tap("st:a:1")    # теперь «нет всех»
        await h.staff_tap("st:a:1")    # и «вернуть все»
        assert await h.point.db.stopped_items() == set()
        await h.stop()

    scenario(run())


def test_all_sizes_stopped_one_by_one_hides_dish(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:s:1:0")
        await h.staff_tap("st:s:1:1")
        await h.tap("cat:shaurma")
        assert "🚫 С курицей — нет в наличии" in h.session.buttons_text(777)
        await h.stop()

    scenario(run())


def test_extras_stop(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:extras")
        assert "✅ Сыр" in h.session.buttons_text(STAFF_A)
        await h.staff_tap("st:e:1")
        assert "🚫 Сыр" in h.session.buttons_text(STAFF_A)

        await h.tap("size:1:0")
        assert "🚫 Сыр — нет в наличии" in h.session.buttons_text(777)
        await h.tap("extra:1:0:1")
        assert any("нет в наличии" in text for text in h.session.answers())
        await h.tap("extras_done:1:0")
        await h.tap("cart")
        assert "Сыр" not in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_staff_tells_apart_same_named_extras(tmp_path):
    from tests.test_config import MENU_SPLIT_EXTRAS

    async def run():
        h = await Harness(make_config(menu=MENU_SPLIT_EXTRAS), tmp_path).start()
        await h.staff_tap("st:extras")
        assert "✅ Грибы (Шаурма)" in h.session.buttons_text(STAFF_A)
        await h.staff_tap("st:e:3")
        assert "🚫 Грибы (Блины)" in h.session.buttons_text(STAFF_A)
        assert "✅ Грибы (Шаурма)" in h.session.buttons_text(STAFF_A)
        await h.tap("dish:2")
        assert any("Грибы — нет в наличии" in b for b in h.session.buttons_text(777))
        await h.stop()

    scenario(run())


def test_item_stopped_while_in_cart_is_caught_at_checkout(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap("dish:3")
        await h.tap("dish:2")
        await h.tap("extras_done:2:0")
        await h.staff_tap("st:d:3")
        await h.tap("checkout")
        screen = h.session.last_screen()
        assert "закончилось: Чай" in screen and "Терияки" in screen
        assert "Чай x" not in screen
        await h.stop()

    scenario(run())


def test_item_stopped_during_confirmation_is_not_ordered(tmp_path):
    """Самый неприятный случай: клиент уже на экране подтверждения, а позиция закончилась."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap("dish:3")
        await h.tap("dish:2")
        await h.tap("extras_done:2:0")
        await h.tap("checkout")
        await h.text("Иван")
        await h.text("15")
        await h.staff_tap("st:d:3")
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        assert any("закончилось: Чай" in text for text in h.session.screens())
        assert "Проверьте заказ" in h.session.last_screen() and "Чай" not in h.session.last_screen()
        await h.tap("confirm")  # подтверждает уже новый, честный состав
        orders = await h.point.db.list_orders()
        assert len(orders) == 1 and "Чай" not in orders[0]["items"]
        await h.stop()

    scenario(run())


def test_whole_cart_stopped_during_confirmation(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.staff_tap("st:d:3")
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        assert "Выберите, пожалуйста, что-нибудь другое" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_extra_stopped_removes_line_with_that_extra(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.tap("size:1:0")
        await h.tap("extra:1:0:1")
        await h.tap("extras_done:1:0")
        await h.staff_tap("st:e:1")
        await h.tap("checkout")
        assert "закончилось: С курицей (350г) + Сыр" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_clear_all(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:d:3")
        await h.staff_tap("st:e:1")
        await staff_command(h, "/stop")
        assert "Чай" in h.session.last_in(STAFF_A) and "добавка Сыр" in h.session.last_in(STAFF_A)
        await h.staff_tap("st:clear")
        assert await h.point.db.stopped_items() == set()
        await h.stop()

    scenario(run())


def test_stop_list_survives_restart_and_is_per_point(tmp_path):
    async def run():
        a = await Harness(make_config(), tmp_path).start()
        await a.staff_tap("st:d:3")
        await a.stop()
        again = await Harness(make_config(), tmp_path).start()
        assert await again.point.db.stopped_items() == {"dish:3"}
        other = await Harness(make_config(slug="b", number=2, staff=-1002), tmp_path).start()
        assert await other.point.db.stopped_items() == set()
        await again.stop()
        await other.stop()

    scenario(run())


def test_stale_stop_buttons_do_not_crash(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.staff_tap("st:d:999")
        await h.staff_tap("st:d:abc")
        await h.staff_tap("st:s:1:99")
        await h.staff_tap("st:s:999:0")
        await h.staff_tap("st:a:999")
        await h.staff_tap("st:e:999")
        await h.staff_tap("st:c:нет_такой")
        await h.staff_tap("st:close")
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


def test_old_stop_items_of_removed_dish_are_harmless(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.point.db.stop_add(["dish:999", "size:999:0", "extra:999"], "Петя", 0)
        await staff_command(h, "/stop")
        assert "999" not in h.session.last_in(STAFF_A)
        await h.text("/start")
        await h.tap("cat:drinks")
        await h.stop()

    scenario(run())


def test_morning_reminder_once_a_day_only_when_needed(tmp_path):
    async def run():
        minsk = ZoneInfo("Europe/Minsk")
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(datetime(2026, 11, 3, 9, 0, tzinfo=minsk).timestamp())
        await h.point.db.stop_add(["dish:3"], "Петя", h.point.timestamp())
        await h.maintenance()
        assert not any("С прошлой смены" in t for t in h.session.sent_to(STAFF_A))  # ещё закрыто

        h.advance(hours=1, minutes=1)
        await h.maintenance()
        await h.maintenance()
        reminders = [t for t in h.session.sent_to(STAFF_A) if "С прошлой смены" in t]
        assert len(reminders) == 1 and "Чай" in reminders[0]
        assert h.session.last_keyboard(STAFF_A) == ["st:root", "st:clear"]

        # На следующий день, если стоп-лист пуст, ничего не приходит.
        await h.point.db.stop_clear()
        h.advance(days=1)
        await h.maintenance()
        assert len([t for t in h.session.sent_to(STAFF_A) if "С прошлой смены" in t]) == 1
        await h.stop()

    scenario(run())
