"""Стоп-лист: какие позиции закончились. Хранится в базе точки, а не в меню.

Запись — это одна из трёх строк: dish:1 (всё блюдо), size:1:0 (один размер), extra:2 (добавка).
"""

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.cart import parse_cart_key
from app.menu import Dish, Menu
from app.point import Point


def dish_item(dish_id: int) -> str:
    return f"dish:{dish_id}"


def size_item(dish_id: int, size_index: int) -> str:
    return f"size:{dish_id}:{size_index}"


def extra_item(extra_id: int) -> str:
    return f"extra:{extra_id}"


def dish_is_stopped(dish: Dish, stopped: set[str]) -> bool:
    """Блюдо недоступно целиком: оно само в стопе или в стопе все его размеры."""
    return dish_item(dish.id) in stopped or all(
        size_item(dish.id, index) in stopped for index in range(len(dish.sizes))
    )


def size_is_stopped(dish: Dish, size_index: int, stopped: set[str]) -> bool:
    return dish_item(dish.id) in stopped or size_item(dish.id, size_index) in stopped


def unavailable_lines(menu: Menu, cart: dict, stopped: set[str]) -> list[str]:
    """Какие строки корзины сейчас нельзя заказать."""
    result = []
    for key in cart:
        dish_id, size_index, extra_ids = parse_cart_key(key)
        if size_is_stopped(menu.dishes[dish_id], size_index, stopped) or any(
            extra_item(extra_id) in stopped for extra_id in extra_ids
        ):
            result.append(key)
    return result


def item_label(menu: Menu, item: str) -> str | None:
    """Название позиции. None — такой позиции в меню уже нет."""
    parts = item.split(":")
    try:
        if parts[0] == "dish":
            return menu.dishes[int(parts[1])].name
        if parts[0] == "size":
            dish = menu.dishes[int(parts[1])]
            size = dish.sizes[int(parts[2])]
            return f"{dish.name} ({size.label})" if size.label else dish.name
        if parts[0] == "extra":
            return f"добавка {menu.extras[int(parts[1])].name}"
    except (KeyError, IndexError, ValueError):
        pass
    return None


def describe_stopped(point: Point, stopped: set[str]) -> str:
    labels = sorted(label for label in (item_label(point.menu, item) for item in stopped) if label)
    return "\n".join(f"• {label}" for label in labels) or "пусто"


def stop_reminder_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📋 Открыть стоп-лист", callback_data="st:root")],
            [InlineKeyboardButton(text="✅ Всё снова есть, вернуть всё", callback_data="st:clear")],
        ]
    )
