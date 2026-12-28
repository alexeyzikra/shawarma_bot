"""Рекламные рассылки: команда /broadcast в личном чате с ботом.

Запускать рассылку могут только numeric ID из manager_ids в marketing.toml.
Команда намеренно не работает в чате сотрудников: черновик не должен
попадаться персоналу, а случайное нажатие в группе не должно ничего отправить.
"""

import secrets

from aiogram import F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from app.keyboards import promo_return_keyboard
from app.marketing import (
    AUDIENCE_ALL,
    AUDIENCE_KINDS,
    AUDIENCE_LOYAL,
    AUDIENCE_ORDERED,
    MAX_BROADCAST_TEXT,
    UNSUBSCRIBE_BUTTON,
    UNSUBSCRIBE_DONE,
    audience_ids,
    audience_note,
    loyalty_rule_text,
)
from app.point import Point
from app.telegram import ack, show, show_keyboard


class BroadcastStates(StatesGroup):
    waiting_text = State()
    choosing_audience = State()
    confirming = State()


BROADCAST_STATE_VALUES = (
    BroadcastStates.waiting_text.state,
    BroadcastStates.choosing_audience.state,
    BroadcastStates.confirming.state,
)


def not_command(message: Message) -> bool:
    """Обычное сообщение, а не команда. Нужно, чтобы /start и /cancel не стали текстом рекламы."""
    return not (message.text or "").startswith("/")


def _button(text: str, data: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=text, callback_data=data)


def audience_keyboard(draft: str, counts: dict[str, int]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button(f"👥 Все — {counts[AUDIENCE_ALL]}", f"bc:a:{draft}:{AUDIENCE_ALL}")],
            [_button(f"🧾 Заказывали — {counts[AUDIENCE_ORDERED]}", f"bc:a:{draft}:{AUDIENCE_ORDERED}")],
            [_button(f"💛 Лояльные — {counts[AUDIENCE_LOYAL]}", f"bc:a:{draft}:{AUDIENCE_LOYAL}")],
            [_button("❌ Отмена", f"bc:x:{draft}")],
        ]
    )


def confirm_keyboard(draft: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [_button("✅ Отправить", f"bc:go:{draft}")],
            [_button("❌ Отмена", f"bc:x:{draft}")],
        ]
    )


def stop_keyboard(broadcast_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[[_button("⏹ Остановить", f"bc:s:{broadcast_id}")]]
    )


def _is_manager(point: Point, user) -> bool:
    return user is not None and point.marketing.is_manager(user.id)


async def _denied(callback: CallbackQuery) -> None:
    await ack(callback, "Это доступно только доверенным менеджерам", show_alert=True)


async def _clear_broadcast_state(state: FSMContext) -> None:
    """Не трогаем корзину обычного клиента, если он случайно набрал /broadcast."""
    if await state.get_state() in BROADCAST_STATE_VALUES:
        await state.clear()


async def broadcast_command(message: Message, state: FSMContext, point: Point) -> None:
    if not _is_manager(point, message.from_user):
        await _clear_broadcast_state(state)
        await message.answer("Эта команда доступна только доверенным менеджерам.")
        return

    await state.clear()
    await state.set_state(BroadcastStates.waiting_text)
    await state.update_data(draft_id=secrets.token_hex(4))
    await message.answer(
        f"Пришлите текст рассылки одним сообщением (до {MAX_BROADCAST_TEXT} символов).\n"
        "Можно с эмодзи и ссылками. Отмена — /cancel."
    )


async def cancel_command(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Создание рассылки отменено.")


async def unsubscribe_command(message: Message, point: Point) -> None:
    await point.db.marketing_opt_out(message.from_user.id, point.timestamp())
    await message.answer(UNSUBSCRIBE_DONE, reply_markup=promo_return_keyboard())


async def receive_text(message: Message, state: FSMContext, point: Point) -> None:
    if not _is_manager(point, message.from_user):
        await _clear_broadcast_state(state)
        await message.answer("Эта команда доступна только доверенным менеджерам.")
        return

    data = await state.get_data()
    if not data.get("draft_id"):
        await state.clear()
        await message.answer("Черновик рассылки потерян. Начните заново: /broadcast")
        return

    text = (message.text or "").strip()
    if not text:
        await message.answer("Пришлите текст обычным сообщением. Отмена — /cancel.")
        return
    if len(text) > MAX_BROADCAST_TEXT:
        await message.answer(
            f"Текст слишком длинный: максимум {MAX_BROADCAST_TEXT} символов. "
            "Пришлите короче или отмените командой /cancel."
        )
        return

    now = point.timestamp()
    counts = {
        kind: len(await audience_ids(point.db, kind, point.marketing, now))
        for kind in AUDIENCE_KINDS
    }
    await state.update_data(text=text)
    await state.set_state(BroadcastStates.choosing_audience)
    await message.answer(
        "Кому отправить? Нажмите кнопку — число получателей посчитано сейчас.\n\n"
        f"Лояльные: {loyalty_rule_text(point.marketing)}.",
        reply_markup=audience_keyboard(data["draft_id"], counts),
    )


async def other_content(message: Message, state: FSMContext, point: Point) -> None:
    """Фото, стикер или текст там, где ждём нажатие кнопки."""
    if not _is_manager(point, message.from_user):
        await _clear_broadcast_state(state)
        await message.answer("Эта команда доступна только доверенным менеджерам.")
        return
    current = await state.get_state()
    if current == BroadcastStates.waiting_text.state:
        await message.answer("Нужен именно текст рассылки одним сообщением. Отмена — /cancel.")
    else:
        await message.answer("Выберите вариант кнопкой под сообщением или отмените командой /cancel.")


async def choose_audience(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    if not _is_manager(point, callback.from_user):
        await _denied(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 4:
        await ack(callback, "Этот экран уже неактуален")
        return
    draft, kind = parts[2], parts[3]
    data = await state.get_data()
    if (
        data.get("draft_id") != draft
        or await state.get_state() != BroadcastStates.choosing_audience.state
        or kind not in AUDIENCE_KINDS
        or not data.get("text")
    ):
        await ack(callback, "Этот экран уже неактуален")
        return

    ids = await audience_ids(point.db, kind, point.marketing, point.timestamp())
    if not ids:
        await ack(callback, "В этой аудитории сейчас никого нет", show_alert=True)
        return

    await ack(callback)
    try:
        await callback.bot.send_message(callback.from_user.id, data["text"])
    except Exception as error:  # noqa: BLE001 - без предпросмотра подтверждать опасно
        point.log.warning("Не удалось показать предпросмотр рассылки: %s", error)
        await callback.message.answer("Не получилось показать предпросмотр. Попробуйте ещё раз.")
        return

    await state.update_data(audience=kind)
    await state.set_state(BroadcastStates.confirming)
    await show(
        callback,
        f"Получателей: {len(ids)}\n"
        f"Аудитория: {audience_note(kind, point.marketing)}\n\n"
        f"Текст выше — предпросмотр. Внизу у каждого будет кнопка «{UNSUBSCRIBE_BUTTON}».\n\n"
        "Отправить?",
        confirm_keyboard(draft),
    )


async def confirm_broadcast(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    if not _is_manager(point, callback.from_user):
        await _denied(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await ack(callback, "Этот экран уже неактуален")
        return
    draft = parts[2]
    data = await state.get_data()
    if (
        data.get("draft_id") != draft
        or await state.get_state() != BroadcastStates.confirming.state
        or not data.get("text")
        or data.get("audience") not in AUDIENCE_KINDS
    ):
        await ack(callback, "Этот экран уже неактуален")
        return

    now = point.timestamp()
    kind = data["audience"]
    ids = await audience_ids(point.db, kind, point.marketing, now)
    if not ids:
        await state.clear()
        await ack(callback, "Получателей больше нет, рассылка не создана")
        await show(callback, "В этой аудитории сейчас никого нет. Рассылка не создана.")
        return

    broadcast_id = await point.db.create_broadcast(
        created_at=now,
        created_by=callback.from_user.id,
        created_by_name=callback.from_user.full_name,
        text=data["text"],
        audience=kind,
        audience_note=audience_note(kind, point.marketing),
        user_ids=ids,
    )
    await state.clear()
    await ack(callback, "Рассылка запущена")
    await show(
        callback,
        f"📣 Рассылка #{broadcast_id} запущена: {len(ids)} получателей.\n"
        "Итог пришлю сюда. Остановить — кнопкой ниже.",
        stop_keyboard(broadcast_id),
    )


async def cancel_callback(callback: CallbackQuery, state: FSMContext, point: Point) -> None:
    if not _is_manager(point, callback.from_user):
        await _denied(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 3:
        await ack(callback, "Этот экран уже неактуален")
        return
    draft = parts[2]
    data = await state.get_data()
    if data.get("draft_id") != draft or await state.get_state() not in BROADCAST_STATE_VALUES:
        await ack(callback, "Этот экран уже неактуален")
        return
    await state.clear()
    await ack(callback, "Отменено")
    await show(callback, "Рассылка отменена.")


async def stop_broadcast(callback: CallbackQuery, point: Point) -> None:
    if not _is_manager(point, callback.from_user):
        await _denied(callback)
        return
    parts = callback.data.split(":")
    if len(parts) != 3 or not parts[2].isdecimal():
        await ack(callback, "Рассылка не найдена")
        return
    broadcast_id = int(parts[2])
    if await point.db.cancel_broadcast(broadcast_id):
        await ack(callback, "Останавливаю рассылку")
    else:
        campaign = await point.db.get_broadcast(broadcast_id)
        await ack(callback, "Рассылка уже завершена" if campaign else "Рассылка не найдена")
    await show_keyboard(callback, None)


async def unsubscribe_button(callback: CallbackQuery, point: Point) -> None:
    await point.db.marketing_opt_out(callback.from_user.id, point.timestamp())
    await ack(callback, "Готово")
    try:
        await show_keyboard(callback, None)
    except Exception as error:  # noqa: BLE001 - сообщение могли переслать, кнопку убрать не обязаны
        point.log.debug("Не удалось убрать кнопку отписки: %s", error)
    await callback.bot.send_message(
        callback.from_user.id, UNSUBSCRIBE_DONE, reply_markup=promo_return_keyboard()
    )


def build_broadcast_router() -> Router:
    router = Router(name="broadcast")
    router.message.filter(F.chat.type == "private")
    router.callback_query.filter(F.message.chat.type == "private")
    broadcast_states = StateFilter(
        BroadcastStates.waiting_text,
        BroadcastStates.choosing_audience,
        BroadcastStates.confirming,
    )

    router.message.register(broadcast_command, Command("broadcast"))
    router.message.register(cancel_command, Command("cancel"), broadcast_states)
    router.message.register(unsubscribe_command, Command("unsubscribe"))
    router.message.register(
        receive_text,
        StateFilter(BroadcastStates.waiting_text),
        not_command,
    )
    router.message.register(other_content, broadcast_states, not_command)

    router.callback_query.register(unsubscribe_button, F.data == "unsub")
    router.callback_query.register(choose_audience, F.data.startswith("bc:a:"))
    router.callback_query.register(confirm_broadcast, F.data.startswith("bc:go:"))
    router.callback_query.register(cancel_callback, F.data.startswith("bc:x:"))
    router.callback_query.register(stop_broadcast, F.data.startswith("bc:s:"))
    return router
