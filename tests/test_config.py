"""Настройки: ошибка в одной точке не должна мешать остальным."""

import re
import shutil
from pathlib import Path

import pytest

from app.cart import cart_total, clean_cart, format_price, make_cart_key
from app.config import load_points, load_settings
from app.menu import ConfigError, load_menu, parse_menu
from tests.helpers import MENU_A, token

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


def write_point(points: Path, slug: str, number: int = 1, staff: int = -100, extra: str = "", menu: str | None = None):
    directory = points / slug
    directory.mkdir(parents=True)
    (directory / "point.toml").write_text(
        f'name = "Точка {slug}"\ntoken = "{token(number)}"\nstaff_chat_id = {staff}\n'
        f'{extra}\n[hours]\ndefault = "10:00-22:00"\n',
        encoding="utf-8",
    )
    if menu is None:
        shutil.copy(EXAMPLES / "test_cafe" / "menu.toml", directory / "menu.toml")
    else:
        (directory / "menu.toml").write_text(menu, encoding="utf-8")
    return directory


def test_good_points_load(tmp_path):
    write_point(tmp_path, "one", 1, -1)
    write_point(tmp_path, "two", 2, -2)
    points, errors = load_points(tmp_path)
    assert [p.slug for p in points] == ["one", "two"]
    assert errors == {}


@pytest.mark.parametrize(
    "broken_toml, expected",
    [
        ('name = "x"\ntoken = "ВСТАВЬ"\nstaff_chat_id = -5\n', "токен"),
        (f'name = "x"\ntoken = "{token(5)}"\nstaff_chat_id = 0\n', "staff_chat_id"),
        (f'name = "x"\ntoken = "{token(5)}"\nstaff_chat_id = -5\n', "[hours]"),
        (f'token = "{token(5)}"\nstaff_chat_id = -5\n', "name"),
        (f'name = "x"\ntoken = "{token(5)}"\nstaf_chat_id = -5\n', "неизвестные поля"),
        (f'name = "x"\ntoken = "{token(5)}"\nstaff_chat_id = -5\ntimezone = "Mars/Base"\n', "часовой пояс"),
        ('name = "незакрытая кавычка\n', "синтаксисе"),
    ],
)
def test_broken_point_does_not_affect_others(tmp_path, broken_toml, expected):
    write_point(tmp_path, "good", 1, -1)
    bad = write_point(tmp_path, "zbad", 2, -2)
    (bad / "point.toml").write_text(broken_toml, encoding="utf-8")
    points, errors = load_points(tmp_path)
    assert [p.slug for p in points] == ["good"]
    assert expected in errors["zbad"]


def test_broken_menu_does_not_affect_others(tmp_path):
    write_point(tmp_path, "good", 1, -1)
    write_point(tmp_path, "zbad", 2, -2, menu="[[category]\n")
    points, errors = load_points(tmp_path)
    assert [p.slug for p in points] == ["good"]
    assert "синтаксисе" in errors["zbad"]


def test_copied_token_and_chat_are_rejected(tmp_path):
    """Самая вероятная ошибка: скопировал конфиг и забыл поменять. Заказы ушли бы чужим."""
    write_point(tmp_path, "a", 1, -1)
    write_point(tmp_path, "b_same_token", 1, -2)
    write_point(tmp_path, "c_same_chat", 3, -1)
    points, errors = load_points(tmp_path)
    assert [p.slug for p in points] == ["a"]
    assert "токен" in errors["b_same_token"]
    assert "чат" in errors["c_same_chat"]


def test_disabled_and_draft_points_are_skipped(tmp_path):
    write_point(tmp_path, "off", 1, -1, extra="enabled = false")
    write_point(tmp_path, "_draft", 2, -2)
    points, errors = load_points(tmp_path)
    assert points == [] and errors == {}


def test_examples_have_valid_menus():
    assert len(load_menu(EXAMPLES / "shaurma_primer" / "menu.toml").dishes) == 35
    assert len(load_menu(EXAMPLES / "test_cafe" / "menu.toml").dishes) == 2


def test_settings_problems_do_not_stop_the_program(tmp_path):
    settings, error = load_settings(tmp_path / "settings.toml")
    assert settings.alert_bot_token is None and "оповещения" in error

    path = tmp_path / "settings.toml"
    path.write_text(f'alert_bot_token = "{token(1)}"\ndev_chat_id = 5\n', encoding="utf-8")
    settings, error = load_settings(path)
    assert error is None and settings.dev_chat_id == 5

    path.write_text('alert_bot_token = "плохой"\ndev_chat_id = 5\n', encoding="utf-8")
    assert load_settings(path)[1] is not None


def test_limits_and_timers_from_file(tmp_path):
    write_point(tmp_path, "one", 1, -1)
    path = tmp_path / "one" / "point.toml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + '\n[limits]\nfirst_order_max = 40.5\nblock_days = 7\n[timers]\nremind_after_minutes = [2]\nauto_cancel_minutes = 5\n',
        encoding="utf-8",
    )
    points, errors = load_points(tmp_path)
    assert errors == {}
    assert points[0].limits.first_order_max == 4050 and points[0].limits.order_max == 15000
    assert points[0].limits.block_days == 7
    assert points[0].timers.remind_after == (2,) and points[0].timers.auto_cancel_after == 5


def test_antispam_limits_have_safe_defaults_and_can_be_changed(tmp_path):
    write_point(tmp_path, "one", 1, -1)
    points, errors = load_points(tmp_path)
    assert errors == {}
    limits = points[0].limits
    assert (
        limits.order_create_limit,
        limits.order_create_window_minutes,
        limits.order_cancel_limit,
        limits.order_cancel_window_minutes,
        limits.support_limit,
        limits.support_window_minutes,
    ) == (10, 30, 5, 30, 5, 30)

    path = tmp_path / "one" / "point.toml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\n[limits]\norder_create_limit = 2\norder_create_window_minutes = 15\n"
        "order_cancel_limit = 1\norder_cancel_window_minutes = 10\n"
        "support_limit = 3\nsupport_window_minutes = 20\n",
        encoding="utf-8",
    )
    points, errors = load_points(tmp_path)
    assert errors == {}
    limits = points[0].limits
    assert (
        limits.order_create_limit,
        limits.order_create_window_minutes,
        limits.order_cancel_limit,
        limits.order_cancel_window_minutes,
        limits.support_limit,
        limits.support_window_minutes,
    ) == (2, 15, 1, 10, 3, 20)


@pytest.mark.parametrize(
    "section",
    [
        "[limits]\nmistake = 1",
        "[limits]\nfirst_order_max = 0",
        "[limits]\nfirst_order_max = 200",  # больше обычного лимита
        "[limits]\nno_show_limit = 0",
        '[limits]\nblock_days = "много"',
        "[timers]\nmistake = 1",
        "[timers]\nremind_after_minutes = [20]",  # позже автоотмены
        "[timers]\nremind_after_minutes = [6, 3]",
        "[timers]\nauto_cancel_minutes = 0",
        "[limits]\norder_create_limit = 0",
        "[limits]\norder_cancel_window_minutes = 0",
        "[limits]\nsupport_window_minutes = \"30\"",
    ],
)
def test_bad_limits_and_timers_stop_only_this_point(tmp_path, section):
    write_point(tmp_path, "good", 1, -1)
    write_point(tmp_path, "zbad", 2, -2)
    path = tmp_path / "zbad" / "point.toml"
    path.write_text(path.read_text(encoding="utf-8") + "\n" + section + "\n", encoding="utf-8")
    points, errors = load_points(tmp_path)
    assert [p.slug for p in points] == ["good"] and "zbad" in errors


def test_examples_become_valid_after_filling_in(tmp_path):
    """Шаблоны из examples/ должны работать: с них начинается каждая новая точка."""
    for number, name in enumerate(("shaurma_primer", "test_cafe"), start=1):
        target = tmp_path / name
        shutil.copytree(EXAMPLES / name, target)
        text = (target / "point.toml").read_text(encoding="utf-8")
        text = re.sub(r'^token = ".*?"', f'token = "{token(number)}"', text, flags=re.M)
        text = re.sub(r"^staff_chat_id = 0", f"staff_chat_id = -{number}", text, flags=re.M)
        (target / "point.toml").write_text(text, encoding="utf-8")
    points, errors = load_points(tmp_path)
    assert errors == {} and len(points) == 2
    assert points[0].limits.max_active_orders == 2  # значения по умолчанию из согласованных правил


def test_support_global_limit_settings_are_optional(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text(f'alert_bot_token = "{token(1)}"\ndev_chat_id = 5\n', encoding="utf-8")
    settings, error = load_settings(path)
    assert error is None
    assert settings.support_global_limit == 20 and settings.support_global_window_minutes == 10

    path.write_text(
        f'alert_bot_token = "{token(1)}"\ndev_chat_id = 5\n'
        "support_global_limit = 7\nsupport_global_window_minutes = 3\n",
        encoding="utf-8",
    )
    settings, error = load_settings(path)
    assert error is None
    assert settings.support_global_limit == 7 and settings.support_global_window_minutes == 3

    path.write_text(
        f'alert_bot_token = "{token(1)}"\ndev_chat_id = 5\nsupport_global_limit = 0\n',
        encoding="utf-8",
    )
    assert "support_global_limit" in load_settings(path)[1]


# --- Меню ---


def menu_with(**changes):
    return {**MENU_A, **changes}


@pytest.mark.parametrize(
    "raw",
    [
        menu_with(category=[]),
        menu_with(dish=[]),
        menu_with(dish=[{"id": 1, "category": "нет такой", "name": "x", "sizes": [{"label": "", "price": 1}]}]),
        menu_with(dish=MENU_A["dish"] + [MENU_A["dish"][0]]),
        menu_with(dish=[{"id": 1, "category": "shaurma", "name": "x", "sizes": []}]),
        menu_with(dish=[{"id": 1, "category": "shaurma", "name": "x", "sizes": [{"label": "", "price": -1}]}]),
        menu_with(dish=[{"id": 1, "category": "shaurma", "name": "x", "sizes": [{"label": "", "price": "10"}]}]),
        menu_with(extra=[{"id": n, "name": "x", "price": 1} for n in range(100, 125)]),  # не влезает в кнопку
        menu_with(unexpected=[1]),
        menu_with(category=[{"id": "shaurma", "title": "Шаурма", "extras": [1, 99]}, MENU_A["category"][1]]),
        menu_with(category=[{"id": "shaurma", "title": "Шаурма", "extras": [1, 1]}, MENU_A["category"][1]]),
        menu_with(category=[{"id": "shaurma", "title": "Шаурма", "extras": "да"}, MENU_A["category"][1]]),
        menu_with(category=[{"id": "shaurma", "title": "Шаурма", "extras": [True]}, MENU_A["category"][1]]),
        menu_with(
            category=[{"id": "к" * 40, "title": "x"}],
            dish=[{"id": 1, "category": "к" * 40, "name": "x", "sizes": [{"label": "", "price": 1}]}],
        ),
    ],
)
def test_bad_menus_are_rejected_at_startup(raw):
    with pytest.raises(ConfigError):
        parse_menu(raw)


# Например: грибы к шаурме и к блинам стоят по-разному, у бургеров своя добавка.
MENU_SPLIT_EXTRAS = {
    "category": [
        {"id": "shaurma", "title": "Шаурма", "extras": [1, 2]},
        {"id": "bliny", "title": "Блины", "extras": [3]},
        {"id": "burgers", "title": "Бургеры", "extras": [4]},
        {"id": "drinks", "title": "Напитки"},
    ],
    "dish": [
        {"id": 1, "category": "shaurma", "name": "Стандарт", "sizes": [{"label": "", "price": 15}]},
        {"id": 2, "category": "bliny", "name": "С курицей", "sizes": [{"label": "", "price": 8.5}]},
        {"id": 3, "category": "burgers", "name": "Нью-Йорк", "sizes": [{"label": "", "price": 14}]},
        {"id": 4, "category": "drinks", "name": "Чай", "sizes": [{"label": "", "price": 2}]},
    ],
    "extra": [
        {"id": 1, "name": "Сыр", "price": 1.8},
        {"id": 2, "name": "Грибы", "price": 1.8},
        {"id": 3, "name": "Грибы", "price": 1.3},
        {"id": 4, "name": "Двойной чеддер", "price": 1.3},
    ],
}


def test_each_category_has_its_own_extras():
    menu = parse_menu(MENU_SPLIT_EXTRAS)
    assert [e.id for e in menu.extras_for(1)] == [1, 2]
    assert [e.id for e in menu.extras_for(2)] == [3]
    assert [e.id for e in menu.extras_for(3)] == [4]
    assert menu.extras_for(4) == []
    assert menu.extra_allowed(1, 2) and not menu.extra_allowed(1, 3)
    assert not menu.extra_allowed(999, 1)
    # Грибы к блинам нельзя положить в корзину к шаурме, даже подделав кнопку.
    assert clean_cart(menu, {"1:0:2": 1, "1:0:3": 1, "2:0:3": 1, "4:0:1": 1}) == {"1:0:2": 1, "2:0:3": 1}
    assert cart_total(menu, {"2:0:3": 1}) == 850 + 130


def test_same_named_extras_are_told_apart_for_staff():
    menu = parse_menu(MENU_SPLIT_EXTRAS)
    assert menu.extra_label(1) == "Сыр"
    assert menu.extra_label(2) == "Грибы (Шаурма)"
    assert menu.extra_label(3) == "Грибы (Блины)"


def test_extras_true_still_means_all_extras():
    """Старые меню с extras = true работают как раньше."""
    menu = parse_menu(MENU_A)
    assert [e.id for e in menu.extras_for(1)] == [1, 2]
    assert menu.extras_for(3) == []


# --- Деньги и корзина ---


def test_money_has_no_float_errors():
    """Сумма из 3 напитков по 2,10: в дробных числах вышло бы 6.300000000000001."""
    menu = parse_menu(MENU_A)
    cart = {make_cart_key(3, 0, []): 3}
    assert cart_total(menu, cart) == 630
    assert format_price(630) == "6,30 руб."
    assert format_price(1250) == "12,50 руб."
    assert format_price(5) == "0,05 руб."


def test_clean_cart_drops_only_what_is_gone():
    menu = parse_menu(MENU_A)
    cart = {
        "1:1:1,2": 2,      # настоящая позиция
        "999:0:": 1,       # блюдо удалено
        "1:9:": 1,         # такого размера больше нет
        "1:0:99": 1,       # такой добавки больше нет
        "3:0:1": 1,        # в напитках добавок не бывает
        "мусор": 1,
        "1:0:": 0,         # неверное количество
    }
    assert clean_cart(menu, cart) == {"1:1:1,2": 2}
