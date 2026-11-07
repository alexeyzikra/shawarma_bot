"""Логика корзины. Никакой работы с Telegram и базой, только расчёты.

Корзина — это словарь {ключ строки: количество}. Ключ кодирует блюдо, размер
и набор добавок: "1:0:2,5". Одинаковые позиции складываются в одну строку,
а разные наборы добавок к одному блюду становятся разными строками.
"""

from app.menu import Menu


def format_price(kopecks: int) -> str:
    """1250 -> '12,50 руб.'"""
    return f"{kopecks // 100},{kopecks % 100:02d} руб."


def make_cart_key(dish_id: int, size_index: int, extra_ids: list[int]) -> str:
    extras_part = ",".join(str(extra_id) for extra_id in sorted(extra_ids))
    return f"{dish_id}:{size_index}:{extras_part}"


def parse_cart_key(key: str) -> tuple[int, int, list[int]]:
    dish_id, size_index, extras_part = key.split(":", 2)
    return int(dish_id), int(size_index), [int(x) for x in extras_part.split(",") if x]


def is_valid_key(menu: Menu, key: str) -> bool:
    """Существует ли такая позиция в текущем меню."""
    try:
        dish_id, size_index, extra_ids = parse_cart_key(key)
    except ValueError:
        return False
    dish = menu.dishes.get(dish_id)
    if dish is None or not 0 <= size_index < len(dish.sizes):
        return False
    if extra_ids and not menu.categories[dish.category].allows_extras:
        return False
    return all(extra_id in menu.extras for extra_id in extra_ids)


def clean_cart(menu: Menu, cart: dict) -> dict:
    """Убирает позиции, которых больше нет в меню.

    Корзина переживает перезапуск, поэтому в ней может лежать блюдо,
    удалённое из меню. Такая строка не должна ломать клиенту заказ.
    """
    return {
        key: qty
        for key, qty in cart.items()
        if isinstance(qty, int) and qty > 0 and is_valid_key(menu, key)
    }


def line_unit_price(menu: Menu, key: str) -> int:
    dish_id, size_index, extra_ids = parse_cart_key(key)
    price = menu.dishes[dish_id].sizes[size_index].price
    return price + sum(menu.extras[extra_id].price for extra_id in extra_ids)


def line_label(menu: Menu, key: str) -> str:
    dish_id, size_index, extra_ids = parse_cart_key(key)
    dish = menu.dishes[dish_id]
    label = dish.name
    size = dish.sizes[size_index]
    if size.label:
        label += f" ({size.label})"
    if extra_ids:
        label += " + " + ", ".join(menu.extras[extra_id].name for extra_id in extra_ids)
    return label


def cart_total(menu: Menu, cart: dict) -> int:
    return sum(line_unit_price(menu, key) * qty for key, qty in cart.items())


def format_cart_text(menu: Menu, cart: dict, header: str = "Ваша корзина:") -> str:
    if not cart:
        return "Корзина пуста 🧺\n\nДобавьте что-нибудь из меню."
    lines = [f"{header}\n"]
    for key, qty in cart.items():
        price = format_price(line_unit_price(menu, key) * qty)
        lines.append(f"• {line_label(menu, key)} x{qty} — {price}")
    lines.append(f"\nИтого: {format_price(cart_total(menu, cart))}")
    return "\n".join(lines)


def items_summary_text(menu: Menu, cart: dict) -> str:
    """Короткая сводка состава для сообщения персоналу."""
    return ", ".join(f"{line_label(menu, key)} x{qty}" for key, qty in cart.items())


def cart_snapshot(menu: Menu, cart: dict) -> list[dict]:
    """Состав заказа для записи в базу: цены на момент заказа, даже если меню потом изменится."""
    return [
        {"key": key, "label": line_label(menu, key), "qty": qty, "unit_price": line_unit_price(menu, key)}
        for key, qty in cart.items()
    ]
