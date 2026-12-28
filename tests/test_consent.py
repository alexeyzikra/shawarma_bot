"""Согласие с политикой конфиденциальности: без него ни меню, ни хранения данных."""

import asyncio
import functools
import inspect
import sqlite3

import pytest

from app.config import Privacy, load_default_privacy, load_points, load_settings
from app.consent import ACCEPT_BUTTON, ACCEPT_PREFIX, POLICY_BUTTON, policy_key
from app.db import MIGRATIONS, Database
from app.runner import prepare_bot
from tests.helpers import CLIENT_ID, Harness, make_config, token
from tests.test_config import write_point

POLICY = Privacy(url="https://example.com/privacy", version=1)
ACCEPT = ACCEPT_PREFIX + policy_key(POLICY)


def scenario(test):
    """Запускает асинхронный тест. Если ему нужен shop, создаёт точку с политикой и закрывает её."""
    parameters = inspect.signature(test).parameters

    @functools.wraps(test)
    def wrapper(tmp_path, **kwargs):
        async def run():
            if "tmp_path" in parameters:
                kwargs["tmp_path"] = tmp_path
            if "shop" not in parameters:
                await test(**kwargs)
                return
            shop = await Harness(make_config(privacy=POLICY), tmp_path).start()
            try:
                await test(shop=shop, **kwargs)
            finally:
                await shop.stop()

        asyncio.run(run())

    visible = [value for name, value in parameters.items() if name not in ("shop", "tmp_path")]
    fixture = inspect.Parameter("tmp_path", inspect.Parameter.POSITIONAL_OR_KEYWORD)
    wrapper.__signature__ = inspect.Signature([fixture, *visible])
    return wrapper


async def reopen(shop: Harness, tmp_path, privacy) -> Harness:
    """Перезапуск бота с другой политикой и той же базой."""
    await shop.stop()
    return await Harness(make_config(privacy=privacy), tmp_path).start()


@scenario
async def test_first_start_asks_for_consent_then_opens_menu(shop):
    await shop.text("/start")
    screen = shop.session.last_screen()
    assert "Точка А" in screen
    assert "правилами заказа" in screen and "обработкой ваших персональных данных" in screen
    assert "сообщения о новинках и акциях" in screen and "отказаться" in screen
    assert "Выберите категорию" not in screen
    assert shop.session.buttons_text(CLIENT_ID) == [POLICY_BUTTON, ACCEPT_BUTTON]
    assert shop.session.requests[-1].reply_markup.inline_keyboard[0][0].url == POLICY.url

    await shop.tap(ACCEPT)
    assert "Выберите категорию" in shop.session.last_screen()
    assert "cat:shaurma" in shop.session.last_keyboard(CLIENT_ID)

    # Второй раз не спрашиваем, заказ проходит как обычно.
    order = await shop.place_order()
    assert order["status"] == "new"


@scenario
async def test_nothing_is_stored_before_consent(shop):
    await shop.text("/start")
    await shop.tap("cat:shaurma")
    assert await shop.point.db.all_client_ids() == set()
    await shop.tap(ACCEPT)
    assert await shop.point.db.all_client_ids() == {CLIENT_ID}


@pytest.mark.parametrize("button", ["categories", "cat:shaurma", "dish:3", "cart", "checkout", "confirm", "promo", "promo:on", "неизвестная"])
@scenario
async def test_buttons_do_not_bypass_consent(shop, button):
    await shop.tap(button)
    assert shop.session.buttons_text(CLIENT_ID) == [POLICY_BUTTON, ACCEPT_BUTTON]
    assert await shop.point.db.list_orders() == []


@scenario
async def test_plain_text_does_not_bypass_consent(shop):
    await shop.text("хочу шаурму")
    assert shop.session.buttons_text(CLIENT_ID) == [POLICY_BUTTON, ACCEPT_BUTTON]


@scenario
async def test_support_and_policy_work_without_consent(shop):
    await shop.text("/privacy")
    assert shop.session.buttons_text(CLIENT_ID) == [POLICY_BUTTON]
    await shop.text("/support")
    await shop.text("вопрос о моих данных")
    assert "отправлено в техподдержку" in shop.session.last_screen()


@scenario
async def test_new_version_asks_again_and_keeps_cart(shop, tmp_path):
    await shop.text("/start")
    await shop.tap(ACCEPT)
    await shop.tap("dish:3")
    new = Privacy(url=POLICY.url, version=2)
    shop = await reopen(shop, tmp_path, new)
    try:
        await shop.tap("cart")
        assert "Мы обновили правила" in shop.session.last_screen()
        # Кнопка от старой версии не засчитывается за согласие с новой.
        await shop.tap(ACCEPT)
        assert "Мы обновили правила" in shop.session.last_screen()
        await shop.tap(ACCEPT_PREFIX + policy_key(new))
        assert "🛒 Корзина ✅" in shop.session.buttons_text(CLIENT_ID)
        assert await shop.point.db.privacy_consents(CLIENT_ID) == {(POLICY.url, 1), (POLICY.url, 2)}
    finally:
        await shop.stop()


@scenario
async def test_active_order_can_be_cancelled_after_policy_change(shop, tmp_path):
    await shop.text("/start")
    await shop.tap(ACCEPT)
    order = await shop.place_order()
    shop = await reopen(shop, tmp_path, Privacy(url=POLICY.url, version=2))
    try:
        await shop.tap(f"co:c:{order['id']}")
        assert (await shop.point.db.get_order(order["id"]))["status"] == "cancelled"
    finally:
        await shop.stop()


@scenario
async def test_repeated_accept_keeps_first_date(shop):
    shop.freeze_time(1_800_000_000)
    await shop.tap(ACCEPT)
    shop.advance(days=1)
    await shop.tap(ACCEPT)
    conn = sqlite3.connect(shop.point.db.path)
    try:
        assert conn.execute("SELECT accepted_at FROM privacy_consents").fetchall() == [(1_800_000_000,)]
    finally:
        conn.close()


@scenario
async def test_staff_chat_is_not_asked(shop):
    await shop.staff_text("/help")
    assert all("политик" not in text for text in shop.session.texts_in(shop.point.config.staff_chat_id))


@scenario
async def test_without_policy_bot_works_as_before(tmp_path):
    shop = await Harness(make_config(), tmp_path).start()
    try:
        await shop.text("/start")
        assert "Выберите категорию" in shop.session.last_screen()
        await shop.text("/privacy")
        assert "telegram.org/privacy-tpa" in shop.session.last_screen()
        # Политику выключили, а кнопка в чате осталась.
        await shop.tap(ACCEPT)
        assert "Выберите категорию" in shop.session.last_screen()
    finally:
        await shop.stop()


@scenario
async def test_privacy_is_in_command_menu(shop):
    await prepare_bot(shop.point, shop.bot)
    default = next(r for r in shop.session.requests if type(r).__name__ == "SetMyCommands" and r.scope is None)
    assert "privacy" in [command.command for command in default.commands]


@scenario
async def test_old_database_gets_consent_table(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    for script in MIGRATIONS[:4]:
        conn.executescript(script)
    conn.execute("PRAGMA user_version=4")
    conn.execute("INSERT INTO bot_users (user_id, first_seen, last_seen) VALUES (5, 1, 1)")
    conn.commit()
    conn.close()
    db = Database(path)
    await db.open()
    try:
        assert await db.all_client_ids() == {5}
        assert await db.privacy_consents(5) == set()
    finally:
        await db.close()


# --- Настройки ---


def test_common_policy_and_own_policy(tmp_path):
    write_point(tmp_path, "common", 1, -1)
    own = write_point(tmp_path, "own", 2, -2)
    with (own / "point.toml").open("a", encoding="utf-8") as file:
        file.write('\n[privacy]\nurl = "https://own.example.com/p"\nversion = 3\n')
    points, errors = load_points(tmp_path, POLICY)
    assert errors == {}
    assert {p.slug: p.privacy for p in points} == {
        "common": POLICY,
        "own": Privacy(url="https://own.example.com/p", version=3),
    }


@pytest.mark.parametrize(
    "section",
    [
        'url = "ВСТАВЬ_ССЫЛКУ"',
        'url = "http://example.com"',
        'url = "https://localhost/p"',
        'url = "https://example.com/a b"',
        "version = 2",
        'url = "https://example.com"\nversion = 0',
        'url = "https://example.com"\nverion = 2',
    ],
)
def test_broken_policy_does_not_disable_alerts(tmp_path, section):
    path = tmp_path / "settings.toml"
    path.write_text(f'alert_bot_token = "{token(9)}"\ndev_chat_id = 5\n\n[privacy]\n{section}\n', encoding="utf-8")
    privacy, error = load_default_privacy(path)
    assert privacy is None and "privacy" in error
    settings, settings_error = load_settings(path)
    assert settings_error is None and settings.dev_chat_id == 5


def test_broken_alert_token_does_not_disable_policy(tmp_path):
    path = tmp_path / "settings.toml"
    path.write_text(f'alert_bot_token = "x"\ndev_chat_id = 5\n[privacy]\nurl = "{POLICY.url}"\n', encoding="utf-8")
    assert load_default_privacy(path) == (POLICY, None)
