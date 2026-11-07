"""Настройки: ошибка в одной точке не должна мешать остальным."""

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
        f'name = "Точка {slug}"\ntoken = "{token(number)}"\nstaff_chat_id = {staff}\n{extra}\n', encoding="utf-8"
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
        menu_with(
            category=[{"id": "к" * 40, "title": "x"}],
            dish=[{"id": 1, "category": "к" * 40, "name": "x", "sizes": [{"label": "", "price": 1}]}],
        ),
    ],
)
def test_bad_menus_are_rejected_at_startup(raw):
    with pytest.raises(ConfigError):
        parse_menu(raw)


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
