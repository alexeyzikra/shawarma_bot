"""Часы работы, лимиты и неявки."""

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import Limits
from app.hours import describe_moment, parse_schedule
from app.menu import ConfigError
from app.rules import block_state
from tests.helpers import CLIENT_ID, STAFF_A, Harness, make_config

MINSK = ZoneInfo("Europe/Minsk")
DAY = 86400


def at(day, hour, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=MINSK)  # 2 ноября 2026 — понедельник


def scenario(coro):
    return asyncio.run(coro)


# --- Расписание ---


def test_regular_hours():
    schedule = parse_schedule({"default": "10:00-22:00"})
    assert schedule.close_time(at(2, 9, 59)) is None
    assert schedule.close_time(at(2, 10, 0)) == at(2, 22, 0)
    assert schedule.close_time(at(2, 21, 59)) == at(2, 22, 0)
    assert schedule.close_time(at(2, 22, 0)) is None
    assert schedule.next_open(at(2, 8)) == at(2, 10)
    assert schedule.next_open(at(2, 23)) == at(3, 10)


def test_hours_through_midnight():
    schedule = parse_schedule({"default": "18:00-02:00"})
    assert schedule.close_time(at(3, 1, 30)) == at(3, 2, 0)  # ночь со вторника начата в понедельник
    assert schedule.close_time(at(3, 2, 0)) is None
    assert schedule.close_time(at(3, 19)) == at(4, 2, 0)


def test_day_off_and_saturday_night_into_day_off():
    schedule = parse_schedule({"default": "10:00-22:00", "sat": "18:00-02:00", "sun": "closed"})
    sunday_night = at(8, 1, 0)  # 8 ноября — воскресенье, ночь начата в субботу
    assert schedule.close_time(sunday_night) == at(8, 2, 0)
    assert schedule.close_time(at(8, 12)) is None
    assert schedule.next_open(at(8, 12)) == at(9, 10)


def test_all_day_does_not_close_at_midnight():
    schedule = parse_schedule({"default": "00:00-24:00"})
    assert (schedule.close_time(at(2, 23, 55)) - at(2, 23, 55)).days >= 1


@pytest.mark.parametrize(
    "raw",
    [None, {}, {"default": "весь день"}, {"default": "25:00-26:00"}, {"default": "10:60-22:00"}, {"mon": "10:00-22:00"},
     {"default": "closed"}, {"default": "10:00-22:00", "понедельник": "closed"}, {"default": 10}],
)
def test_bad_schedules_are_rejected(raw):
    with pytest.raises(ConfigError):
        parse_schedule(raw)


def test_describe_moment():
    assert describe_moment(at(2, 10), at(2, 8)) == "сегодня в 10:00"
    assert describe_moment(at(3, 10), at(2, 23)) == "завтра в 10:00"
    assert describe_moment(at(5, 10), at(2, 23)) == "05.11 в 10:00"


# --- Часы работы в сценарии клиента ---


def test_closed_point_shows_menu_but_refuses_order(tmp_path):
    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 3).timestamp())
        await h.text("/start")
        assert "Сейчас мы закрыты" in h.session.last_screen() and "сегодня в 10:00" in h.session.last_screen()
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "Сейчас мы закрыты" in h.session.last_screen()
        assert "Чай" in h.session.last_screen()  # корзина на месте
        assert await h.dispatcher.storage.get_state(_key(h)) is None
        assert h.session.texts_in(STAFF_A) == []
        await h.stop()

    scenario(run())


def _key(h):
    from aiogram.fsm.storage.base import StorageKey

    return StorageKey(bot_id=h.bot.id, chat_id=CLIENT_ID, user_id=CLIENT_ID)


def test_orders_stop_shortly_before_closing(tmp_path):
    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 21, 55).timestamp())
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "скоро закрываемся" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_pickup_cannot_be_after_closing(tmp_path):
    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 21, 30).timestamp())
        await h.fill_cart_and_reach_confirm(minutes="45")
        assert "от 1 до 30" in h.session.last_screen() and "закрываемся в 22:00" in h.session.last_screen()
        await h.text("25")
        assert "Проверьте заказ" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_point_closes_while_client_is_confirming(tmp_path):
    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 21, 40).timestamp())
        await h.fill_cart_and_reach_confirm(minutes="15")
        h.advance(minutes=14)
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        assert "закрываемся" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_order_window_closes_during_confirmation_even_for_short_pickup(tmp_path):
    """Время прихода ещё укладывается, но заказы за 10 минут до закрытия уже не принимаются."""

    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 21, 45).timestamp())
        await h.fill_cart_and_reach_confirm(minutes="1")
        h.advance(minutes=6)  # 21:51, до закрытия 9 минут
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        assert "скоро закрываемся" in h.session.last_screen()
        assert "Чай" in h.session.last_screen()  # корзина на месте
        await h.stop()

    scenario(run())


def test_client_blocked_during_confirmation_cannot_order(tmp_path):
    """Клиент держал экран подтверждения открытым, а персонал в это время отметил вторую неявку."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await h.fill_cart_and_reach_confirm()
        for _ in range(2):
            order_id = await h.point.db.create_order(CLIENT_ID, "c", "Иван", [], 100, 1, now=h.point.timestamp())
            await h.point.db.transition(
                order_id, ("sending",), "no_show", h.point.timestamp(), fields={"no_show_at": h.point.timestamp()}
            )
            h.advance(minutes=1)
        await h.tap("confirm")
        assert all(order["status"] == "no_show" for order in await h.point.db.list_orders())
        assert "Предзаказ недоступен" in h.session.last_screen()
        assert h.session.texts_in(STAFF_A) == []
        await h.stop()

    scenario(run())


def test_active_limit_is_rechecked_at_confirmation(tmp_path):
    """Второй экран подтверждения, открытый заранее, не должен обойти лимит активных заказов."""

    async def run():
        h = await Harness(make_config(limits=Limits(max_active_orders=1)), tmp_path).start()
        await h.fill_cart_and_reach_confirm()
        await h.point.db.create_order(CLIENT_ID, "c", "Иван", [], 100, 30)
        await h.tap("confirm")
        assert "уже есть активные заказы" in h.session.last_screen()
        assert h.session.texts_in(STAFF_A) == []
        await h.stop()

    scenario(run())


def test_time_runs_out_before_confirm_asks_new_time(tmp_path):
    async def run():
        h = await Harness(make_config(hours={"default": "10:00-22:00"}), tmp_path).start()
        h.freeze_time(at(2, 21, 0).timestamp())
        await h.fill_cart_and_reach_confirm(minutes="55")
        h.advance(minutes=10)
        await h.tap("confirm")
        assert await h.point.db.list_orders() == []
        assert "уже закроемся" in h.session.last_screen()
        await h.text("30")
        await h.tap("confirm")
        assert len(await h.point.db.list_orders()) == 1
        await h.stop()

    scenario(run())


# --- Лимиты ---


def test_first_order_limit_then_higher_limit(tmp_path):
    async def run():
        limits = Limits(first_order_max=1000, order_max=2000)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        h.freeze_time()
        await h.text("/start")
        await h.tap("dish:3")
        for _ in range(5):
            await h.tap("inc:3:0:")  # 6 чаёв по 2,10 = 12,60
        await h.tap("checkout")
        assert "Первый заказ" in h.session.last_screen() and "10,00 руб." in h.session.last_screen()
        for _ in range(2):
            await h.tap("dec:3:0:")  # 4 чая = 8,40
        await h.tap("checkout")
        assert "Как вас зовут" in h.session.last_screen()
        await h.text("Иван")
        await h.text("10")
        await h.tap("confirm")
        order = (await h.point.db.list_orders())[-1]
        await h.staff_tap(f"o:a:{order['id']}:10")
        h.advance(hours=7)
        await h.maintenance()
        assert (await h.point.db.get_order(order["id"]))["status"] == "done"

        # Забрал заказ: теперь действует обычный лимит.
        await h.text("/start")
        await h.tap("dish:3")
        for _ in range(5):
            await h.tap("inc:3:0:")
        await h.tap("checkout")
        assert "Как вас зовут" in h.session.last_screen()
        for _ in range(4):
            await h.tap("inc:3:0:")  # 10 чаёв = 21,00
        await h.tap("checkout")
        assert "20,00 руб." in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_declined_order_does_not_count_as_trusted(tmp_path):
    async def run():
        limits = Limits(first_order_max=300, order_max=2000)
        h = await Harness(make_config(limits=limits), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:x:{order['id']}:busy:new")
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("inc:3:0:")
        await h.tap("checkout")
        assert "Первый заказ" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_active_orders_limit(tmp_path):
    async def run():
        h = await Harness(make_config(limits=Limits(max_active_orders=2)), tmp_path).start()
        h.freeze_time()
        first = await h.place_order()
        await h.place_order()
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "уже есть активные заказы (2)" in h.session.last_screen()

        await h.tap(f"co:c:{first['id']}")  # отменил один: снова можно
        await h.tap("cart")
        await h.tap("checkout")
        assert "Как вас зовут" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_accepted_order_past_pickup_is_no_longer_active(tmp_path):
    async def run():
        h = await Harness(make_config(limits=Limits(max_active_orders=1)), tmp_path).start()
        h.freeze_time()
        order = await h.place_order(minutes="10")
        await h.staff_tap(f"o:a:{order['id']}:10")
        h.advance(minutes=15)
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "Как вас зовут" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_cart_size_is_limited(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.tap("dish:3")
        for _ in range(30):
            await h.tap("inc:3:0:")
        await h.tap("cart")
        assert "x20" in h.session.last_screen()
        await h.stop()

    scenario(run())


# --- Неявки ---


def test_block_state_rules():
    limit, window, block = 2, 60, 30
    assert block_state([], limit, window, block) == (None, 0)
    assert block_state([0], limit, window, block) == (None, 1)
    assert block_state([0, 10 * DAY], limit, window, block) == (10 * DAY + 30 * DAY, 0)
    # Неявки дальше окна не суммируются.
    assert block_state([0, 61 * DAY], limit, window, block) == (None, 1)
    # После блокировки счёт идёт заново: одна новая неявка ещё не блокирует.
    assert block_state([0, DAY, 40 * DAY], limit, window, block) == (DAY + 30 * DAY, 1)


def test_no_show_too_early_is_refused(tmp_path):
    """Не даём по ошибке отметить неявку клиенту, который ещё может прийти."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order(minutes="30")
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.staff_tap(f"o:r:{order['id']}")
        await h.staff_tap(f"o:n:{order['id']}")
        assert (await h.point.db.get_order(order["id"]))["status"] == "ready"
        assert any("Ещё рано" in text for text in h.session.answers())

        h.advance(minutes=31)
        await h.staff_tap(f"o:n:{order['id']}")
        assert (await h.point.db.get_order(order["id"]))["status"] == "no_show"
        await h.stop()

    scenario(run())


async def make_no_show(h, minutes="10"):
    order = await h.place_order(minutes=minutes)
    await h.staff_tap(f"o:a:{order['id']}:10")
    h.advance(minutes=15)
    await h.staff_tap(f"o:n:{order['id']}")
    return order


def test_first_no_show_warns_second_blocks_only_at_this_point(tmp_path):
    async def run():
        a = await Harness(make_config(), tmp_path).start()
        a.freeze_time()
        await make_no_show(a)
        assert "отмечен как незабранный" in a.session.last_screen()
        assert "клиент не пришёл" in a.session.sent_to(STAFF_A)[-1]
        assert "заблокирован" not in a.session.sent_to(STAFF_A)[-1]

        await make_no_show(a)
        assert "предзаказ недоступен до" in a.session.last_screen()
        assert "заблокирован до" in a.session.sent_to(STAFF_A)[-1]
        assert any(data.startswith("m:ub:") for data in a.session.last_keyboard(STAFF_A))

        # Заблокированный клиент видит понятное объяснение, корзина на месте.
        await a.text("/start")
        await a.tap("dish:3")
        await a.tap("checkout")
        assert "Предзаказ недоступен" in a.session.last_screen() and "Чай" in a.session.last_screen()

        # В другой точке этот же клиент заказывает спокойно: данные не смешиваются.
        b = await Harness(make_config(slug="b", number=2, staff=-1002, name="Б"), tmp_path).start()
        await b.place_order()
        assert "отправлен" in b.session.last_screen()
        await a.stop()
        await b.stop()

    scenario(run())


def test_block_expires_by_itself(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        await make_no_show(h)
        h.advance(days=31)
        order = await h.place_order()
        assert order["status"] == "new"
        await h.stop()

    scenario(run())


def test_mistaken_no_show_can_be_undone_and_block_disappears(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        second = await make_no_show(h)
        await h.staff_tap(f"o:u:{second['id']}")
        assert "снята" in h.session.last_screen()
        assert "отменена" in h.session.sent_to(STAFF_A)[-1]
        assert (await h.point.db.get_order(second["id"]))["status"] == "ready"
        fresh = await h.place_order()
        assert fresh["status"] == "new"
        await h.stop()

    scenario(run())


def test_unblock_from_staff_chat_and_client_is_told(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        await make_no_show(h)

        await h.staff_text("/blocked")
        assert "Иван" in h.session.last_in(STAFF_A)
        assert f"m:ul:{CLIENT_ID}" in h.session.last_keyboard(STAFF_A)
        await h.staff_tap(f"m:ul:{CLIENT_ID}")
        assert "снова доступен" in h.session.last_screen()
        assert any("Заблокированных клиентов нет" in text for text in h.session.texts_in(STAFF_A))
        h.advance(minutes=1)
        assert (await h.place_order())["status"] == "new"

        # Счёт начался заново: одна новая неявка не блокирует сразу.
        await make_no_show(h)
        assert "отмечен как незабранный" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_unblock_keeps_the_no_show_record(tmp_path):
    """Найдено в настоящем Telegram: разблокировка затирала запись о неявке, а это след для контроля кассы."""
    from aiogram.methods import EditMessageReplyMarkup, EditMessageText

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        await make_no_show(h)
        record_buttons = h.session.last_keyboard(STAFF_A)
        assert f"m:ub:{CLIENT_ID}" in record_buttons

        edits_before = len([m for m in h.session.requests if isinstance(m, EditMessageText)])
        await h.staff_tap(f"m:ub:{CLIENT_ID}", name="Маша")
        edits_after = len([m for m in h.session.requests if isinstance(m, EditMessageText)])
        assert edits_after == edits_before  # текст записи не меняли
        assert any(isinstance(m, EditMessageReplyMarkup) and m.reply_markup is None for m in h.session.requests)
        assert "Блокировка снята: Иван (снял Маша)" in h.session.sent_to(STAFF_A)[-1]
        assert "снова доступен" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_client_cannot_unblock_himself(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        await make_no_show(h)
        await h.tap(f"m:ub:{CLIENT_ID}")
        await h.tap(f"m:ub:{CLIENT_ID}", chat_id=-777, chat_type="supergroup")  # и из чужой группы
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("checkout")
        assert "Предзаказ недоступен" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_staff_sees_no_show_history_on_order(tmp_path):
    async def run():
        h = await Harness(make_config(limits=Limits(no_show_limit=5)), tmp_path).start()
        h.freeze_time()
        await make_no_show(h)
        await h.place_order()
        assert "неявок: 1" in h.session.sent_to(STAFF_A)[-1]
        await h.stop()

    scenario(run())
