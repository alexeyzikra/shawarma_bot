"""Ответы персонала на заказ: всё, что видят клиент, персонал и менеджер."""

import asyncio

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage

from app.config import Limits, Timers
from app.orders import order_text
from app.outbox import to_staff
from tests.helpers import CLIENT_ID, STAFF_A, FakeSession, Harness, make_config


def scenario(coro):
    return asyncio.run(coro)


def test_order_reaches_staff_with_buttons(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()

        client_screen = h.session.last_screen()
        assert "отправлен" in client_screen and "принят" not in client_screen  # пока никто не подтвердил
        assert "оплата при получении" in client_screen

        staff = h.session.last_in(STAFF_A)
        assert f"№{order['id']}" in staff and "Иван" in staff and "Новый клиент" in staff
        buttons = h.session.last_keyboard(STAFF_A)
        assert f"o:a:{order['id']}:c" in buttons and f"o:a:{order['id']}:15" in buttons and f"o:d:{order['id']}" in buttons
        assert "2,10 руб." in staff
        await h.stop()

    scenario(run())


def test_accept_with_minutes_tells_client_when_to_come(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order(minutes="5")
        await h.staff_tap(f"o:a:{order['id']}:20")

        expected = h.point.clock_text(h.point.timestamp() + 20 * 60)
        text = h.session.last_screen()
        assert "принят" in text and f"готов к {expected}" in text and "Оплата при получении" in text
        assert h.session.last_keyboard(CLIENT_ID) == [f"co:c:{order['id']}"]

        saved = await h.point.db.get_order(order["id"])
        assert saved["status"] == "accepted" and saved["status_by"] == "Петя"
        assert f"Принят (Петя), готов к {expected}" in h.session.last_in(STAFF_A)
        assert f"o:r:{order['id']}" in h.session.last_keyboard(STAFF_A)
        assert len(h.session.sent_to(STAFF_A)) == 1  # статус правит заказ и не шумит новым сообщением
        await h.stop()

    scenario(run())


def test_accept_at_client_time(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order(minutes="25")
        await h.staff_tap(f"o:a:{order['id']}:c")
        saved = await h.point.db.get_order(order["id"])
        assert saved["ready_by"] == saved["created_at"] + 25 * 60
        await h.stop()

    scenario(run())


def test_client_time_button_disappears_when_time_has_passed(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order(minutes="1")
        h.advance(minutes=2)
        await h.staff_tap(f"o:d:{order['id']}")
        await h.staff_tap(f"o:b:{order['id']}")
        assert f"o:a:{order['id']}:c" not in h.session.last_keyboard(STAFF_A)
        await h.stop()

    scenario(run())


def test_ready_tells_client(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.staff_tap(f"o:r:{order['id']}", name="Маша")
        assert "готов, можно забирать" in h.session.last_screen()
        assert "Готов (Маша)" in h.session.last_in(STAFF_A)
        assert h.session.last_keyboard(STAFF_A) == [f"o:n:{order['id']}"]
        await h.stop()

    scenario(run())


def test_decline_needs_a_second_tap_and_gives_reason(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:d:{order['id']}")
        assert (await h.point.db.get_order(order["id"]))["status"] == "new"  # первое нажатие ещё не отказ
        assert f"o:x:{order['id']}:busy:new" in h.session.last_keyboard(STAFF_A)

        await h.staff_tap(f"o:x:{order['id']}:busy:new")
        saved = await h.point.db.get_order(order["id"])
        assert saved["status"] == "declined" and saved["status_note"] == "Слишком много заказов"
        assert "слишком много заказов" in h.session.last_screen() and "Платить ничего не нужно" in h.session.last_screen()
        assert "Отказ по заказу" in h.session.sent_to(STAFF_A)[-1] and "Петя" in h.session.sent_to(STAFF_A)[-1]
        await h.stop()

    scenario(run())


def test_decline_because_item_ran_out_suggests_stop_list(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:x:{order['id']}:item:new")
        assert any("/stop" in text for text in h.session.sent_to(STAFF_A))
        await h.stop()

    scenario(run())


def test_can_decline_after_accepting(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.staff_tap(f"o:x:{order['id']}:other:accepted")
        assert (await h.point.db.get_order(order["id"]))["status"] == "declined"
        await h.stop()

    scenario(run())


def test_two_staff_pressing_at_once_first_wins(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path, FakeSession(latency=0.01)).start()
        order = await h.place_order()
        before = len(h.session.screens())
        await asyncio.gather(
            h.tap(f"o:a:{order['id']}:10", chat_id=STAFF_A, chat_type="supergroup", user_id=500, name="Петя"),
            h.tap(f"o:x:{order['id']}:busy:new", chat_id=STAFF_A, chat_type="supergroup", user_id=501, name="Маша"),
            h.tap(f"o:a:{order['id']}:30", chat_id=STAFF_A, chat_type="supergroup", user_id=502, name="Коля"),
        )
        events = await h.point.db.order_events(order["id"])
        assert len([e for e in events if e["status"] in ("accepted", "declined")]) == 1
        assert len(h.session.screens()) == before + 1  # клиент получил одно сообщение, а не три
        assert "Этот заказ уже обработан" in h.session.answers()
        await h.stop()

    scenario(run())


def test_decline_screen_opened_before_accept_does_not_work_after_it(tmp_path):
    """Настоящая гонка: Маша открыла отказ, Петя принял заказ, клиент не должен получить оба ответа."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:d:{order['id']}", name="Маша")
        decline = next(d for d in h.session.last_keyboard(STAFF_A) if ":busy:" in d)
        await h.staff_tap(f"o:a:{order['id']}:10", name="Петя")
        await h.staff_tap(decline, name="Маша")
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        assert not any("не может выполнить" in text for text in h.session.screens())
        assert "Этот заказ уже обработан" in h.session.answers()
        await h.stop()

    scenario(run())


def test_old_button_does_nothing_after_status_changed(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:x:{order['id']}:busy:new")
        before = h.session.screens()
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.staff_tap(f"o:r:{order['id']}")
        assert (await h.point.db.get_order(order["id"]))["status"] == "declined"
        assert h.session.screens() == before
        await h.stop()

    scenario(run())


def test_staff_actions_work_only_in_staff_chat(tmp_path):
    """Клиент в личке или менеджер не должны управлять заказами."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.tap(f"o:a:{order['id']}:10")                                    # из лички клиента
        await h.tap(f"o:a:{order['id']}:10", chat_id=-777, chat_type="supergroup")  # из чужой группы
        assert (await h.point.db.get_order(order["id"]))["status"] == "new"
        await h.text("/stop")
        assert not any("стоп-листе" in text for text in h.session.screens())
        await h.stop()

    scenario(run())


def test_broken_buttons_do_not_crash(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        for data in ("o:a:abc:10", "o:a:999:10", f"o:a:{order['id']}", f"o:a:{order['id']}:x", "o:d:999", "o:x:999:busy:new",
                     f"o:x:{order['id']}:nonsense:new", f"o:x:{order['id']}:busy", f"o:x:{order['id']}:busy:ready", "o:r:", "o:n:abc", "o:u:999", "o:b:999", "o:a:"):
            await h.staff_tap(data)
        assert (await h.point.db.get_order(order["id"]))["status"] == "new"
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


# --- Отмена клиентом ---


def test_client_can_cancel_before_and_after_accept(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.tap(f"co:c:{order['id']}")
        assert "отменён" in h.session.last_screen()
        assert (await h.point.db.get_order(order["id"]))["status"] == "cancelled"
        assert h.session.last_keyboard(STAFF_A) == []

        second = await h.place_order()
        await h.staff_tap(f"o:a:{second['id']}:20")
        await h.tap(f"co:c:{second['id']}")
        assert (await h.point.db.get_order(second["id"]))["status"] == "cancelled"
        assert any("Готовить не нужно" in text for text in h.session.sent_to(STAFF_A))
        assert any("Клиент отменил" in text for text in h.session.sent_to(STAFF_A))
        await h.stop()

    scenario(run())


def test_client_cannot_cancel_ready_order(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.staff_tap(f"o:r:{order['id']}")
        await h.tap(f"co:c:{order['id']}")
        assert (await h.point.db.get_order(order["id"]))["status"] == "ready"
        assert any("уже готов" in text for text in h.session.answers())
        await h.stop()

    scenario(run())


def test_client_cannot_cancel_someone_elses_order(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.tap(f"co:c:{order['id']}", chat_id=999, user_id=999)
        assert (await h.point.db.get_order(order["id"]))["status"] == "new"
        await h.stop()

    scenario(run())


def test_cancel_racing_with_accept_ends_cancelled(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path, FakeSession(latency=0.01)).start()
        order = await h.place_order()
        await asyncio.gather(
            h.tap(f"co:c:{order['id']}"),
            h.tap(f"o:a:{order['id']}:10", chat_id=STAFF_A, chat_type="supergroup", user_id=500, name="Петя"),
        )
        # Отмена после принятия разрешена, так что в любом порядке итог один: заказ отменён.
        assert (await h.point.db.get_order(order["id"]))["status"] == "cancelled"
        assert any("Клиент отменил" in text for text in h.session.sent_to(STAFF_A))
        await h.stop()

    scenario(run())


# --- Молчание персонала ---


def test_reminders_then_auto_cancel(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        staff_before = len(h.session.sent_to(STAFF_A))

        h.advance(minutes=2)
        await h.maintenance()
        assert len(h.session.sent_to(STAFF_A)) == staff_before

        h.advance(minutes=1)
        await h.maintenance()
        await h.maintenance()  # второй проход не должен дублировать напоминание
        assert len(h.session.sent_to(STAFF_A)) == staff_before + 1
        assert "ждёт ответа уже 3 мин" in h.session.sent_to(STAFF_A)[-1]

        h.advance(minutes=3)
        await h.maintenance()
        assert "ждёт ответа уже 6 мин" in h.session.sent_to(STAFF_A)[-1]

        h.advance(minutes=4)
        await h.maintenance()
        saved = await h.point.db.get_order(order["id"])
        assert saved["status"] == "expired"
        assert "не успела подтвердить" in h.session.last_screen() and "Платить ничего не нужно" in h.session.last_screen()
        assert "отменён автоматически" in h.session.sent_to(STAFF_A)[-1]
        # После автоотмены кнопка уже ничего не делает.
        await h.staff_tap(f"o:a:{order['id']}:10")
        assert (await h.point.db.get_order(order["id"]))["status"] == "expired"
        await h.stop()

    scenario(run())


def test_answered_order_gets_no_reminders(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:30")
        count = len(h.session.sent_to(STAFF_A))
        h.advance(minutes=20)
        await h.maintenance()
        assert len(h.session.sent_to(STAFF_A)) == count
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        await h.stop()

    scenario(run())


def test_custom_timers_are_respected(tmp_path):
    async def run():
        config = make_config(timers=Timers(remind_after=(1,), auto_cancel_after=2))
        h = await Harness(config, tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        h.advance(minutes=2)
        await h.maintenance()
        assert (await h.point.db.get_order(order["id"]))["status"] == "expired"
        await h.stop()

    scenario(run())


def test_long_downtime_expires_without_a_burst_of_reminders(tmp_path):
    """Бот был выключен час: не нужно присылать все пропущенные напоминания подряд."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        count = len(h.session.sent_to(STAFF_A))
        h.advance(hours=1)
        await h.maintenance()
        assert (await h.point.db.get_order(order["id"]))["status"] == "expired"
        assert not any("ждёт ответа" in text for text in h.session.sent_to(STAFF_A)[count:])
        await h.stop()

    scenario(run())


def test_auto_close_counts_order_as_issued(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:10")
        h.advance(hours=5)
        await h.maintenance()
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        h.advance(hours=2)
        await h.maintenance()
        assert (await h.point.db.get_order(order["id"]))["status"] == "done"
        assert h.session.last_keyboard(STAFF_A) == []
        await h.stop()

    scenario(run())


# --- Надёжность уведомлений ---


def test_client_notification_survives_network_failure(tmp_path):
    """Сеть пропала сразу после «Принять»: статус сохранён, а сообщение уйдёт позже."""

    async def run():
        down = {"on": False}

        def fail(method):
            if down["on"] and isinstance(method, SendMessage):
                return TelegramNetworkError(method=method, message="нет сети")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        order = await h.place_order()
        down["on"] = True
        await h.staff_tap(f"o:a:{order['id']}:10")
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        assert not any("принят!" in text for text in h.session.screens())

        down["on"] = False
        await h.maintenance()
        assert any("принят!" in text for text in h.session.screens())
        assert await h.point.db.outbox_pending() == []
        await h.stop()

    scenario(run())


def test_notifications_survive_restart(tmp_path):
    async def run():
        down = {"on": True}

        def fail(method):
            if down["on"] and isinstance(method, SendMessage) and method.chat_id == CLIENT_ID:
                return TelegramNetworkError(method=method, message="нет сети")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm()
        down["on"] = False
        await h.tap("confirm")
        order = (await h.point.db.list_orders())[-1]
        down["on"] = True
        await h.staff_tap(f"o:a:{order['id']}:10")
        await h.stop()

        after = await Harness(make_config(), tmp_path).start()
        await after.maintenance()
        assert any("принят!" in text for text in after.session.screens())
        await after.stop()

    scenario(run())


def test_client_who_blocked_bot_does_not_stop_the_queue(tmp_path):
    async def run():
        def fail(method):
            if isinstance(method, SendMessage) and method.chat_id == CLIENT_ID:
                return TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.fill_cart_and_reach_confirm(minutes="15")
        await h.tap("confirm")
        order = (await h.point.db.list_orders())[-1]
        await h.staff_tap(f"o:a:{order['id']}:10")
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        assert await h.point.db.outbox_pending() == []
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


def test_staff_chat_broken_alerts_developer_and_keeps_messages(tmp_path):
    """Запись об отказе — это контроль кассы, терять её нельзя, даже если чат недоступен."""

    async def run():
        broken = {"on": False}

        def fail(method):
            if broken["on"] and isinstance(method, SendMessage) and method.chat_id == STAFF_A:
                return TelegramForbiddenError(method=method, message="Forbidden: bot was kicked")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        order = await h.place_order()
        broken["on"] = True
        await h.staff_tap(f"o:x:{order['id']}:busy:new")
        assert any("чат сотрудников" in text for text in h.alerts._queue)
        assert len(await h.point.db.outbox_pending()) == 1

        broken["on"] = False
        await h.maintenance()
        assert "Отказ по заказу" in h.session.sent_to(STAFF_A)[-1]
        assert await h.point.db.outbox_pending() == []
        await h.stop()

    scenario(run())


def test_stuck_staff_messages_never_delay_clients(tmp_path):
    """Настоящий риск: сотни застрявших сообщений в чат не должны останавливать сообщения клиентам."""

    async def run():
        def fail(method):
            if isinstance(method, SendMessage) and method.text.startswith("застряло"):
                return TelegramForbiddenError(method=method, message="Forbidden: bot was kicked")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        order = await h.place_order()
        now = h.point.timestamp()
        await h.point.db.enqueue([to_staff(order, f"застряло {n}") for n in range(300)], now)
        await h.staff_tap(f"o:a:{order['id']}:10")
        assert any("принят!" in text for text in h.session.screens())
        await h.stop()

    scenario(run())


def test_important_events_reply_to_order_with_sound(tmp_path):
    """Правка сообщения не даёт уведомления, поэтому о важном менеджер узнаёт новым сообщением."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.staff_tap(f"o:x:{order['id']}:busy:new")
        saved = await h.point.db.get_order(order["id"])
        update = [m for m in h.session.requests if isinstance(m, SendMessage) and m.chat_id == STAFF_A][-1]
        assert update.reply_parameters.message_id == saved["staff_message_id"]
        assert not update.disable_notification
        await h.stop()

    scenario(run())


def test_every_action_is_written_to_the_journal(tmp_path):
    """Журнал отвечает на вопрос владельца: кто и когда что нажал."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order = await h.place_order()
        await h.staff_tap(f"o:a:{order['id']}:10", name="Петя")
        await h.staff_tap(f"o:r:{order['id']}", name="Маша")
        h.advance(minutes=20)
        await h.staff_tap(f"o:n:{order['id']}", name="Маша")
        await h.staff_tap(f"o:u:{order['id']}", name="Петя")
        events = await h.point.db.order_events(order["id"])
        assert [(e["status"], e["actor_name"]) for e in events] == [
            ("new", None), ("accepted", "Петя"), ("ready", "Маша"), ("no_show", "Маша"), ("ready", "Петя"),
        ]
        await h.stop()

    scenario(run())


def test_stuck_sending_order_is_reported_to_client(tmp_path):
    """Процесс упал в момент отправки заказа: клиент не должен ждать вечно."""

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        h.freeze_time()
        order_id = await h.point.db.create_order(
            CLIENT_ID, "client", "Иван", [{"label": "Чай", "qty": 1, "unit_price": 210, "key": "3:0:"}],
            210, 15, now=h.point.timestamp(),
        )
        h.advance(minutes=1)
        await h.maintenance()
        assert (await h.point.db.get_order(order_id))["status"] == "sending"
        h.advance(minutes=3)
        await h.maintenance()
        assert (await h.point.db.get_order(order_id))["status"] == "undelivered"
        assert "не удалось передать" in h.session.last_screen()
        await h.stop()

    scenario(run())


def test_order_text_keeps_customer_text_plain(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order(name="<b>Вася</b>")
        text = order_text(h.point, await h.point.db.get_order(order["id"]))
        assert "<b>Вася</b>" in text
        await h.stop()

    scenario(run())


def test_buttons_keep_working_after_group_becomes_supergroup(tmp_path):
    """Найдено в настоящем Telegram: после смены id кнопки старых заказов переставали работать."""
    new_id = -100555

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        order = await h.place_order()
        await h.point.apply_chat_migration(new_id)

        # Нажатие на старом сообщении (старый id группы) работает.
        await h.staff_tap(f"o:a:{order['id']}:10")
        assert (await h.point.db.get_order(order["id"]))["status"] == "accepted"
        # И из новой супергруппы тоже.
        await h.tap(f"o:r:{order['id']}", chat_id=new_id, chat_type="supergroup", user_id=500, name="Петя")
        assert (await h.point.db.get_order(order["id"]))["status"] == "ready"
        # А из посторонней группы — нет.
        await h.tap(f"o:n:{order['id']}", chat_id=-777, chat_type="supergroup", user_id=500)
        assert (await h.point.db.get_order(order["id"]))["status"] == "ready"
        await h.stop()

    scenario(run())


def test_migration_service_message_is_noticed_immediately(tmp_path):
    """Telegram присылает в группу служебное сообщение о смене id: бот узнаёт о ней сразу."""
    from aiogram.types import Chat, Message, Update, User

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        update = Update(
            update_id=99,
            message=Message(
                message_id=5, date=0, chat=Chat(id=STAFF_A, type="group"),
                from_user=User(id=500, is_bot=False, first_name="Давид"), migrate_to_chat_id=-100777,
            ),
        )
        await h.dispatcher.feed_update(h.bot, update)
        assert await h.point.staff_chat_id() == -100777
        assert any("сменил id" in text for text in h.alerts._queue)

        # Повторное известие о той же смене не шумит.
        h.alerts._queue.clear()
        await h.point.apply_chat_migration(-100777)
        assert list(h.alerts._queue) == []
        await h.stop()

    scenario(run())


def test_order_message_is_refreshed_in_old_chat_after_migration(tmp_path):
    from aiogram.exceptions import TelegramBadRequest
    from aiogram.methods import EditMessageText

    new_id = -100555

    async def run():
        def fail(method):
            if isinstance(method, EditMessageText) and method.chat_id == new_id:
                return TelegramBadRequest(method=method, message="Bad Request: message to edit not found")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        order = await h.place_order()
        await h.point.apply_chat_migration(new_id)
        await h.staff_tap(f"o:a:{order['id']}:10")
        edits = [m for m in h.session.requests if isinstance(m, EditMessageText) and m.chat_id == STAFF_A]
        assert edits and "Принят" in edits[-1].text
        await h.stop()

    scenario(run())


def test_open_orders_are_reposted_after_group_migration(tmp_path):
    """Найдено в настоящем Telegram: нажатия под сообщениями старой группы боту вообще не приходят.

    Поэтому после смены id бот присылает незакрытые заказы в новую группу со свежими кнопками.
    """
    new_id = -100555

    async def run():
        h = await Harness(make_config(limits=Limits(max_active_orders=5)), tmp_path).start()
        waiting = await h.place_order()
        accepted = await h.place_order()
        await h.staff_tap(f"o:a:{accepted['id']}:10")
        cancelled = await h.place_order()
        await h.tap(f"co:c:{cancelled['id']}")

        await h.point.apply_chat_migration(new_id)
        await h.maintenance()
        reposted = h.session.sent_to(new_id)
        assert "кнопки под старыми сообщениями перестали работать" in reposted[0]
        assert len(reposted) == 3  # пояснение и два незакрытых заказа, отменённый не нужен
        assert f"№{waiting['id']}" in reposted[1] and f"№{accepted['id']}" in reposted[2]

        # Новые кнопки работают, а сообщение заказа теперь ссылается на новое.
        new_message_id = (await h.point.db.get_order(waiting["id"]))["staff_message_id"]
        assert new_message_id != waiting["staff_message_id"]
        await h.tap(f"o:a:{waiting['id']}:15", chat_id=new_id, chat_type="supergroup", user_id=500, name="Петя")
        assert (await h.point.db.get_order(waiting["id"]))["status"] == "accepted"

        # Второй проход ничего не присылает повторно.
        await h.maintenance()
        assert len([t for t in h.session.sent_to(new_id) if "перестали работать" in t]) == 1
        await h.stop()

    scenario(run())


def test_repost_retries_if_network_fails(tmp_path):
    new_id = -100555

    async def run():
        down = {"on": True}

        def fail(method):
            if down["on"] and isinstance(method, SendMessage) and method.chat_id == new_id:
                return TelegramNetworkError(method=method, message="нет сети")

        h = await Harness(make_config(), tmp_path, FakeSession(fail=fail)).start()
        await h.place_order()
        await h.point.apply_chat_migration(new_id)
        await h.maintenance()
        assert h.session.sent_to(new_id) == []
        down["on"] = False
        await h.maintenance()
        assert len(h.session.sent_to(new_id)) == 2
        await h.stop()

    scenario(run())


def test_no_repost_message_when_nothing_is_open(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.point.apply_chat_migration(-100555)
        await h.maintenance()
        assert h.session.sent_to(-100555) == []
        await h.stop()

    scenario(run())
