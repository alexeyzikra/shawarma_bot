"""Сценарий рекламной рассылки: команда, подтверждение, отправка и отписка."""

import asyncio

from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage

import app.broadcast as broadcast_module
from app.broadcast import broadcast_step
from app.marketing import (
    PROMO_BUTTON,
    PROMO_OFF,
    PROMO_ON,
    UNSUBSCRIBE_BUTTON,
    UNSUBSCRIBE_DONE,
    MarketingConfig,
    audience_ids,
)
from tests.helpers import MANAGER_ID, CLIENT_ID, FakeSession, Harness, make_config


def scenario(coro):
    return asyncio.run(coro)


async def create_campaign(h, user_ids, text="Реклама", audience="all"):
    return await h.point.db.create_broadcast(
        created_at=h.point.timestamp(),
        created_by=MANAGER_ID,
        created_by_name="Менеджер",
        text=text,
        audience=audience,
        audience_note="Все",
        user_ids=user_ids,
    )


def test_manager_creates_and_sends_broadcast_from_private_chat(tmp_path):
    async def run():
        marketing = MarketingConfig(manager_ids=(MANAGER_ID,))
        h = await Harness(make_config(), tmp_path, marketing=marketing).start()
        await h.text("/start")  # клиент становится известен боту

        await h.manager_text("/broadcast")
        assert "Пришлите текст" in h.session.last_in(MANAGER_ID)
        await h.manager_text("Скидка 20% на всё!")

        buttons = h.session.last_keyboard(MANAGER_ID)
        all_button = next(data for data in buttons if data.endswith(":all"))
        # Менеджер тоже получает рекламу: так он видит, как она выглядит и доходит ли.
        assert "👥 Все — 2" in h.session.buttons_text(MANAGER_ID)
        await h.manager_tap(all_button)

        assert "Получателей: 2" in h.session.last_in(MANAGER_ID)
        assert "Скидка 20% на всё!" in h.session.texts_in(MANAGER_ID)  # предпросмотр
        assert "Не получать уведомления о новинках и акциях" in h.session.last_in(MANAGER_ID)
        confirm_button = next(
            data for data in h.session.last_keyboard(MANAGER_ID) if data.startswith("bc:go:")
        )
        await h.manager_tap(confirm_button)

        campaign = await h.point.db.get_broadcast(1)
        assert campaign["status"] == "queued" and campaign["total"] == 2
        assert "Рассылка #1 запущена" in h.session.last_in(MANAGER_ID)
        assert h.session.last_keyboard(MANAGER_ID) == ["bc:s:1"]

        while await broadcast_step(h.point, h.bot):
            pass

        assert "Скидка 20% на всё!" in h.session.sent_to(CLIENT_ID)
        assert h.session.sent_to(MANAGER_ID).count("Скидка 20% на всё!") == 2  # предпросмотр и сама рассылка
        assert h.session.last_keyboard(CLIENT_ID) == ["unsub"]
        assert h.session.buttons_text(CLIENT_ID) == [UNSUBSCRIBE_BUTTON]
        assert "Рассылка #1 завершена" in h.session.last_in(MANAGER_ID)
        assert "Отправлено: 2" in h.session.last_in(MANAGER_ID)
        assert (await h.point.db.get_broadcast(1))["status"] == "done"
        assert await h.point.db.outbox_pending() == []
        await h.stop()

    scenario(run())


def test_broadcast_without_manager_ids_is_disabled(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.manager_text("/broadcast")
        assert "только доверенным менеджерам" in h.session.last_in(MANAGER_ID)
        assert await h.point.db.unfinished_broadcast() is None
        await h.stop()

    scenario(run())


def test_ordinary_client_cannot_start_broadcast(tmp_path):
    async def run():
        h = await Harness(
            make_config(), tmp_path, marketing=MarketingConfig(manager_ids=(MANAGER_ID,))
        ).start()
        await h.text("/broadcast")
        assert "только доверенным менеджерам" in h.session.last_screen()
        assert await h.point.db.unfinished_broadcast() is None
        await h.stop()

    scenario(run())


def test_cancel_before_confirmation_creates_nothing(tmp_path):
    async def run():
        h = await Harness(
            make_config(), tmp_path, marketing=MarketingConfig(manager_ids=(MANAGER_ID,))
        ).start()
        await h.manager_text("/broadcast")
        await h.manager_text("/cancel")
        assert "отменено" in h.session.last_in(MANAGER_ID)

        await h.manager_text("/broadcast")
        await h.manager_text("Черновик")
        cancel = next(data for data in h.session.last_keyboard(MANAGER_ID) if data.startswith("bc:x:"))
        await h.manager_tap(cancel)
        assert "отменена" in h.session.last_in(MANAGER_ID)
        assert await h.point.db.unfinished_broadcast() is None
        await h.stop()

    scenario(run())


def test_non_manager_cannot_confirm_someone_elses_draft(tmp_path):
    async def run():
        h = await Harness(
            make_config(), tmp_path, marketing=MarketingConfig(manager_ids=(MANAGER_ID,))
        ).start()
        await h.text("/start")  # чтобы в аудитории «Все» был хотя бы один клиент
        await h.manager_text("/broadcast")
        await h.manager_text("Чужой черновик")
        all_button = next(data for data in h.session.last_keyboard(MANAGER_ID) if data.endswith(":all"))
        await h.manager_tap(all_button)
        confirm = next(
            data for data in h.session.last_keyboard(MANAGER_ID) if data.startswith("bc:go:")
        )

        await h.tap(confirm)  # это нажал обычный клиент, а не менеджер
        assert "только доверенным менеджерам" in h.session.answers()[-1]
        assert await h.point.db.unfinished_broadcast() is None

        # Черновик менеджера при этом не пострадал: он всё ещё может подтвердить.
        await h.manager_tap(confirm)
        assert await h.point.db.unfinished_broadcast() is not None
        await h.stop()

    scenario(run())


def test_stop_prevents_remaining_sending(tmp_path):
    async def run():
        h = await Harness(
            make_config(),
            tmp_path,
            marketing=MarketingConfig(manager_ids=(MANAGER_ID,)),
        ).start()
        campaign_id = await create_campaign(h, [CLIENT_ID, 778], text="Останови меня")
        await h.manager_tap(f"bc:s:{campaign_id}")
        assert "Останавливаю рассылку" in h.session.answers()

        while await broadcast_step(h.point, h.bot):
            pass

        campaign = await h.point.db.get_broadcast(campaign_id)
        assert campaign["status"] == "cancelled"
        assert campaign["finished_at"] is not None
        assert "Останови меня" not in h.session.sent_to(CLIENT_ID)
        assert "Останови меня" not in h.session.sent_to(778)
        assert "остановлена" in h.session.last_in(MANAGER_ID)
        await h.stop()

    scenario(run())


def test_sending_resumes_without_sending_already_done_targets(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        campaign_id = await create_campaign(h, [CLIENT_ID, 778], text="После перезапуска")
        await h.point.db.mark_target_sent(campaign_id, CLIENT_ID, h.point.timestamp())

        while await broadcast_step(h.point, h.bot):
            pass

        assert "После перезапуска" not in h.session.sent_to(CLIENT_ID)
        assert "После перезапуска" in h.session.sent_to(778)
        counts = await h.point.db.broadcast_counts(campaign_id)
        assert counts == {"sent": 2}
        assert (await h.point.db.get_broadcast(campaign_id))["status"] == "done"
        await h.stop()

    scenario(run())


def test_unreachable_client_is_marked_and_does_not_stop_others(tmp_path):
    async def run():
        def fail(method):
            if isinstance(method, SendMessage) and method.chat_id == 778:
                return TelegramForbiddenError(method=method, message="Forbidden: bot was blocked by the user")

        h = await Harness(make_config(), tmp_path, session=FakeSession(fail=fail)).start()
        campaign_id = await create_campaign(h, [CLIENT_ID, 778], text="Кому-то не дойдёт")
        while await broadcast_step(h.point, h.bot):
            pass

        counts = await h.point.db.broadcast_counts(campaign_id)
        assert counts == {"sent": 1, "unreachable": 1}
        assert 778 in await h.point.db.marketing_excluded_ids()
        assert "Кому-то не дойдёт" in h.session.sent_to(CLIENT_ID)
        await h.stop()

    scenario(run())


def test_network_error_keeps_target_pending_and_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(broadcast_module, "SEND_PAUSE", 0)
    monkeypatch.setattr(broadcast_module, "NETWORK_SLEEP", 0)

    async def run():
        offline = {"value": True}

        def fail(method):
            if (
                offline["value"]
                and isinstance(method, SendMessage)
                and method.chat_id == CLIENT_ID
                and method.text == "Сеть вернётся"
            ):
                return TelegramNetworkError(method=method, message="нет сети")

        h = await Harness(make_config(), tmp_path, session=FakeSession(fail=fail)).start()
        campaign_id = await create_campaign(h, [CLIENT_ID], text="Сеть вернётся")

        assert await broadcast_step(h.point, h.bot)  # попытка не удалась, получатель остался pending
        assert (await h.point.db.broadcast_counts(campaign_id)) == {"pending": 1}
        assert (await h.point.db.get_broadcast(campaign_id))["status"] == "sending"

        offline["value"] = False
        while await broadcast_step(h.point, h.bot):
            pass
        assert (await h.point.db.broadcast_counts(campaign_id)) == {"sent": 1}
        assert (await h.point.db.get_broadcast(campaign_id))["status"] == "done"
        await h.stop()

    scenario(run())


def test_unsubscribe_button_removes_client_from_audience(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        campaign_id = await create_campaign(h, [CLIENT_ID], text="Акция")
        while await broadcast_step(h.point, h.bot):
            pass

        await h.tap("unsub")
        assert CLIENT_ID in await h.point.db.marketing_excluded_ids()
        assert h.session.last_in(CLIENT_ID) == UNSUBSCRIBE_DONE
        assert await audience_ids(
            h.point.db, "all", MarketingConfig(), h.point.timestamp()
        ) == []
        assert (await h.point.db.get_broadcast(campaign_id))["status"] == "done"
        await h.stop()

    scenario(run())


def test_unsubscribe_command_works_without_button(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.text("/unsubscribe")
        assert CLIENT_ID in await h.point.db.marketing_excluded_ids()
        assert h.session.last_in(CLIENT_ID) == UNSUBSCRIBE_DONE
        await h.stop()

    scenario(run())


def test_client_can_subscribe_again_after_unsubscribing(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()

        async def audience():
            return await audience_ids(h.point.db, "all", MarketingConfig(), h.point.timestamp())

        await h.text("/start")
        assert PROMO_BUTTON in h.session.buttons_text(CLIENT_ID)

        # И кнопка под рекламой, и команда предлагают путь обратно.
        for unsubscribe in (h.tap("unsub"), h.text("/unsubscribe")):
            await unsubscribe
            assert h.session.last_in(CLIENT_ID) == UNSUBSCRIBE_DONE
            assert h.session.last_keyboard(CLIENT_ID) == ["promo"]
            assert await audience() == []

            # Обычные действия сами по себе не подписывают обратно.
            await h.text("/start")
            assert await audience() == []

            await h.tap("promo")
            assert h.session.last_screen() == PROMO_OFF
            assert h.session.last_keyboard(CLIENT_ID) == ["promo:on", "categories"]
            assert await audience() == []

            await h.tap("promo:on")
            assert h.session.last_screen() == PROMO_ON
            assert h.session.last_keyboard(CLIENT_ID) == ["promo:off", "categories"]
            assert await audience() == [CLIENT_ID]
        await h.stop()

    scenario(run())


def test_promo_screen_can_turn_messages_off_and_keeps_cart(tmp_path):
    async def run():
        h = await Harness(make_config(), tmp_path).start()
        await h.text("/start")
        await h.tap("dish:3")
        await h.tap("promo")
        assert h.session.last_screen() == PROMO_ON
        await h.tap("promo:off")
        assert h.session.last_screen() == PROMO_OFF
        assert CLIENT_ID in await h.point.db.marketing_excluded_ids()

        await h.tap("categories")
        assert "🛒 Корзина ✅" in h.session.buttons_text(CLIENT_ID)
        await h.stop()

    scenario(run())


def test_background_loop_sends_and_can_be_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(broadcast_module, "SEND_PAUSE", 0)
    monkeypatch.setattr(broadcast_module, "IDLE_SLEEP", 0.01)

    async def run():
        h = await Harness(make_config(), tmp_path).start()
        campaign_id = await create_campaign(h, [CLIENT_ID], text="Фоновая отправка")
        task = asyncio.create_task(broadcast_module.broadcast_loop(h.point, h.bot))
        try:
            for _ in range(200):
                if (await h.point.db.get_broadcast(campaign_id))["status"] == "done":
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("фоновая рассылка не завершилась")
            assert "Фоновая отправка" in h.session.sent_to(CLIENT_ID)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await h.stop()

    scenario(run())
