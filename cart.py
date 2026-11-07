# Логика корзины. Одна строка корзины — это конкретное блюдо + конкретный
# размер + конкретный набор добавок (добавки не бывают сами по себе, только
# прикреплённые к блюду). Ключ строки кодирует все три части, поэтому две
# одинаковые по составу позиции складываются в одну строку с количеством,
# а разные наборы добавок к одному и тому же блюду — это разные строки.

from menu import DISHES_BY_ID, EXTRAS_BY_ID
from utils import format_price


def make_cart_key(dish_id: int, size_index: int, extra_ids: list) -> str:
    extras_part = ",".join(str(e) for e in sorted(extra_ids))
    return f"{dish_id}:{size_index}:{extras_part}"


def parse_cart_key(key: str):
    dish_id_str, size_index_str, extras_part = key.split(":", 2)
    extra_ids = [int(x) for x in extras_part.split(",") if x]
    return int(dish_id_str), int(size_index_str), extra_ids


def line_unit_price(dish_id: int, size_index: int, extra_ids: list) -> float:
    price = DISHES_BY_ID[dish_id]["sizes"][size_index]["price"]
    price += sum(EXTRAS_BY_ID[e]["price"] for e in extra_ids)
    return price


def line_label(dish_id: int, size_index: int, extra_ids: list) -> str:
    dish = DISHES_BY_ID[dish_id]
    size = dish["sizes"][size_index]
    label = dish["name"]
    if size["label"]:
        label += f" ({size['label']})"
    if extra_ids:
        extras_names = ", ".join(EXTRAS_BY_ID[e]["name"] for e in extra_ids)
        label += f" + {extras_names}"
    return label


def cart_total(cart: dict) -> float:
    total = 0.0
    for key, qty in cart.items():
        dish_id, size_index, extra_ids = parse_cart_key(key)
        total += line_unit_price(dish_id, size_index, extra_ids) * qty
    return total


def format_cart_text(cart: dict, header: str = "Ваша корзина:") -> str:
    if not cart:
        return "Корзина пуста 🧺\n\nДобавьте что-нибудь из меню."
    lines = [f"{header}\n"]
    for key, qty in cart.items():
        dish_id, size_index, extra_ids = parse_cart_key(key)
        unit_price = line_unit_price(dish_id, size_index, extra_ids)
        label = line_label(dish_id, size_index, extra_ids)
        lines.append(f"• {label} x{qty} — {format_price(unit_price * qty)}")
    lines.append(f"\nИтого: {format_price(cart_total(cart))}")
    return "\n".join(lines)


def items_summary_text(cart: dict) -> str:
    """Короткая сводка состава заказа для сообщения персоналу."""
    parts = []
    for key, qty in cart.items():
        dish_id, size_index, extra_ids = parse_cart_key(key)
        parts.append(f"{line_label(dish_id, size_index, extra_ids)} x{qty}")
    return ", ".join(parts)
