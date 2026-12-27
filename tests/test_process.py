"""Настоящий запуск `python -m app` против локального HTTP-сервера, изображающего Telegram.

Здесь нет подмены кода: работают настоящие сеть, процесс, сигналы остановки,
файлы конфигов и базы. Проверяем то, что обещано про надёжность: сломанный
конфиг и отозванный токен не мешают другим точкам, а после остановки и даже
аварийного убийства процесса ни корзины, ни нажатия не теряются.
"""

import asyncio
import json
import shutil
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from aiohttp import web

from tests.helpers import token

ROOT = Path(__file__).resolve().parent.parent
ALPHA, BETA, REVOKED, ALERT = token(1), token(2), token(3), token(4)
STAFF_ALPHA, STAFF_BETA = -1001, -1002
CLIENT = 777
OWNER = 700


class FakeTelegramServer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []  # (токен, метод, параметры)
        self.queues: dict[str, list[dict]] = {}
        self.next_update = 1
        self.polled: dict[str, float] = {}
        self.never_started: set[str] = set()
        self.site = None
        self.runner = None
        self.url = ""

    async def start(self) -> None:
        app = web.Application()
        app.router.add_post("/bot{token}/{method}", self.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await self.site.start()
        port = self.site._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"

    async def stop(self) -> None:
        await self.runner.cleanup()

    def push(self, bot_token: str, update: dict) -> None:
        update["update_id"] = self.next_update
        self.next_update += 1
        self.queues.setdefault(bot_token, []).append(update)

    def push_text(
        self, bot_token: str, text: str, chat_id: int = CLIENT, chat_type: str = "private",
        user_id: int | None = None,
    ) -> None:
        self.push(bot_token, {"message": {
            "message_id": self.next_update, "date": int(time.time()),
            "chat": {"id": chat_id, "type": chat_type},
            "from": {
                "id": CLIENT if user_id is None else user_id,
                "is_bot": False, "first_name": "Клиент", "username": "client",
            },
            "text": text,
        }})

    def push_tap(self, bot_token: str, data: str, chat_id: int = CLIENT, chat_type: str = "private") -> None:
        self.push(bot_token, {"callback_query": {
            "id": str(self.next_update), "chat_instance": "1", "data": data,
            "from": {"id": CLIENT if chat_id == CLIENT else 500, "is_bot": False, "first_name": "Петя"},
            "message": {
                "message_id": 1, "date": int(time.time()), "text": "экран",
                "chat": {"id": chat_id, "type": chat_type},
            },
        }})

    def sent(self, bot_token: str, chat_id: int | None = None) -> list[dict]:
        return [
            params for who, method, params in self.calls
            if who == bot_token and method in ("sendMessage", "editMessageText")
            and (chat_id is None or int(params["chat_id"]) == chat_id)
        ]

    def method_calls(self, bot_token: str, method_name: str) -> list[dict]:
        return [params for who, method, params in self.calls if who == bot_token and method == method_name]

    async def handle(self, request: web.Request) -> web.Response:
        bot_token, method = request.match_info["token"], request.match_info["method"]
        params = dict(await request.post())
        if bot_token == REVOKED:
            return web.json_response({"ok": False, "error_code": 401, "description": "Unauthorized"}, status=401)

        if method == "getUpdates":
            self.polled[bot_token] = time.monotonic()
            queue = self.queues.setdefault(bot_token, [])
            offset = int(params.get("offset", 0) or 0)
            queue[:] = [u for u in queue if u["update_id"] >= offset]
            deadline = time.monotonic() + 0.2
            while not queue and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            return web.json_response({"ok": True, "result": list(queue)})

        self.calls.append((bot_token, method, params))
        # Как настоящий Telegram, когда человек не нажимал /start в этом боте.
        if bot_token in self.never_started and method == "sendChatAction":
            return web.json_response({"ok": False, "error_code": 400, "description": "Bad Request: chat not found"}, status=400)
        # Как настоящий Telegram: по этому флагу очередь действительно очищается.
        if method == "deleteWebhook" and params.get("drop_pending_updates") in ("true", "True"):
            self.queues.setdefault(bot_token, []).clear()
        if method == "getMe":
            bot_id = int(bot_token.split(":")[0])
            result = {"id": bot_id, "is_bot": True, "first_name": "bot", "username": f"bot{bot_id}"}
        elif method in ("sendMessage", "editMessageText", "sendDocument"):
            result = {
                "message_id": len(self.calls), "date": int(time.time()),
                "chat": {"id": int(params.get("chat_id", CLIENT)), "type": "private"},
                "text": params.get("text", ""),
            }
        elif method == "getChatMemberCount":
            result = 2
        else:
            result = True
        return web.json_response({"ok": True, "result": result})


def buttons_of(messages: list[dict]) -> str:
    """Подписи всех кнопок. В запросе они закодированы, поэтому просто искать текст нельзя."""
    keyboards = [json.loads(message["reply_markup"]) for message in messages if message.get("reply_markup")]
    return " ".join(button["text"] for keyboard in keyboards for row in keyboard["inline_keyboard"] for button in row)


def make_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    points = home / "points"
    points.mkdir(parents=True)
    (home / "settings.toml").write_text(f'alert_bot_token = "{ALERT}"\ndev_chat_id = 1\n', encoding="utf-8")

    def point(slug: str, name: str, bot_token: str, staff: int) -> Path:
        directory = points / slug
        directory.mkdir()
        (directory / "point.toml").write_text(
            f'name = "{name}"\ntoken = "{bot_token}"\nstaff_chat_id = {staff}\n'
            f'[hours]\ndefault = "00:00-24:00"\n',
            encoding="utf-8",
        )
        shutil.copy(ROOT / "examples" / "test_cafe" / "menu.toml", directory / "menu.toml")
        return directory

    point("alpha", "Альфа", ALPHA, STAFF_ALPHA)
    beta = point("beta", "Бета", BETA, STAFF_BETA)
    (beta / "marketing.toml").write_text(f"stats_ids = [{OWNER}]\n", encoding="utf-8")
    point("revoked", "Отозванная", REVOKED, -1003)
    broken = point("broken", "Сломанная", token(5), -1004)
    (broken / "menu.toml").write_text("[[category]\nэто не TOML", encoding="utf-8")
    return home


async def wait_for(condition, what: str, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"не дождались: {what}")


class AppProcess:
    def __init__(self, home: Path, api_url: str, log_path: Path) -> None:
        self.env = {"SHAWARMA_HOME": str(home), "SHAWARMA_TELEGRAM_API": api_url, "PATH": "/usr/bin:/bin"}
        self.log_path = log_path
        self.process = None

    async def start(self) -> None:
        self.log = self.log_path.open("ab")
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-B", "-m", "app", cwd=ROOT, env=self.env, stdout=self.log, stderr=subprocess.STDOUT,
        )

    async def stop(self, sig=signal.SIGTERM) -> int:
        self.process.send_signal(sig)
        code = await asyncio.wait_for(self.process.wait(), 30)
        self.log.close()
        return code


def count_orders(db_path: Path) -> list[tuple]:
    connection = sqlite3.connect(db_path)
    rows = connection.execute("SELECT customer_name, total, status FROM orders").fetchall()
    connection.close()
    return rows


def test_real_process_end_to_end(tmp_path):
    async def run():
        server = FakeTelegramServer()
        await server.start()
        home = make_home(tmp_path)
        log_path = tmp_path / "app.log"
        app = AppProcess(home, server.url, log_path)
        await app.start()
        try:
            # 1. Сломанный конфиг и отозванный токен не мешают рабочим точкам.
            await wait_for(lambda: ALPHA in server.polled and BETA in server.polled, "опрос двух рабочих точек")
            alerts = lambda: "\n".join(p["text"] for p in server.sent(ALERT, 1))
            await wait_for(lambda: "broken" in alerts(), "оповещение о сломанном конфиге")
            await wait_for(lambda: "revoked" in alerts(), "оповещение об отозванном токене")
            assert "Работает точек: 3" in alerts()

            # 2. Нажатия, сделанные за время простоя, не удаляются при запуске.
            assert all(
                p.get("drop_pending_updates") in (None, "false", "False")
                for p in server.method_calls(ALPHA, "deleteWebhook")
            )

            # 3. У каждой точки своё название, меню и чат.
            server.push_text(ALPHA, "/start")
            await wait_for(lambda: "«Альфа»" in str(server.sent(ALPHA, CLIENT)), "приветствие Альфы")
            server.push_text(BETA, "/start")
            await wait_for(lambda: "«Бета»" in str(server.sent(BETA, CLIENT)), "приветствие Беты")

            # 4. Заказ в Бете доходит только в её чат. Имя с «<» отправляется без разбора HTML.
            for step in ("dish:2", "checkout"):
                server.push_tap(BETA, step)
            await wait_for(lambda: "Как вас зовут" in str(server.sent(BETA)), "вопрос об имени")
            server.push_text(BETA, "Вася <3")
            await wait_for(lambda: "Через сколько" in str(server.sent(BETA)), "вопрос о времени")
            server.push_text(BETA, "20")
            await wait_for(lambda: "Проверьте заказ" in str(server.sent(BETA)), "экран подтверждения")
            server.push_tap(BETA, "confirm")
            await wait_for(lambda: server.sent(BETA, STAFF_BETA), "заказ в чате Беты")
            staff_message = server.sent(BETA, STAFF_BETA)[0]
            assert "Вася <3" in staff_message["text"]
            assert "parse_mode" not in staff_message
            assert "o:a:1:15" in staff_message["reply_markup"]
            assert server.sent(ALPHA, STAFF_ALPHA) == []

            # 4а. Весь путь заказа по настоящему HTTP: кнопки, ответы, очередь сообщений.
            server.push_tap(BETA, "o:a:1:15", STAFF_BETA, "supergroup")
            await wait_for(lambda: "принят!" in str(server.sent(BETA, CLIENT)), "сообщение клиенту о принятии")
            accepted = next(p for p in server.sent(BETA, CLIENT) if "принят!" in p["text"])
            assert "co:c:1" in accepted["reply_markup"]  # кнопка отмены из очереди сообщений дошла целой
            server.push_tap(BETA, "o:r:1", STAFF_BETA, "supergroup")
            await wait_for(lambda: "можно забирать" in str(server.sent(BETA, CLIENT)), "сообщение о готовности")

            # 4б. Стоп-лист в служебном чате, статистика — только в личке доверенного лица.
            server.push_text(BETA, "/stop", STAFF_BETA, "supergroup")
            await wait_for(lambda: "в стоп-листе" in str(server.sent(BETA, STAFF_BETA)), "экран стоп-листа")
            server.push_tap(BETA, "st:d:2", STAFF_BETA, "supergroup")
            await wait_for(lambda: "🚫 Лимонад" in buttons_of(server.sent(BETA, STAFF_BETA)), "позицию в стопе")
            server.push_text(BETA, "/stats", OWNER, "private", user_id=OWNER)
            await wait_for(lambda: "Заказов через бота: 1" in str(server.sent(BETA, OWNER)), "статистику в личке")

            # 4в. Важное событие: новое сообщение ответом на заказ, из очереди через настоящий HTTP.
            server.push_tap(ALPHA, "dish:2")
            server.push_tap(ALPHA, "checkout")
            await wait_for(lambda: "Как вас зовут" in str(server.sent(ALPHA)), "вопрос об имени в Альфе")
            server.push_text(ALPHA, "Тест")
            await wait_for(lambda: "Через сколько" in str(server.sent(ALPHA)), "вопрос о времени в Альфе")
            server.push_text(ALPHA, "10")
            await wait_for(lambda: "Проверьте заказ" in str(server.sent(ALPHA)), "подтверждение в Альфе")
            server.push_tap(ALPHA, "confirm")
            await wait_for(lambda: server.sent(ALPHA, STAFF_ALPHA), "заказ в чате Альфы")
            server.push_tap(ALPHA, "o:x:1:busy:new", STAFF_ALPHA, "supergroup")
            await wait_for(lambda: "Отказ по заказу" in str(server.sent(ALPHA, STAFF_ALPHA)), "запись об отказе")
            note = next(p for p in server.sent(ALPHA, STAFF_ALPHA) if "Отказ по заказу" in p["text"])
            assert "message_id" in note["reply_parameters"] and "disable_notification" not in note

            def alpha_count(text: str) -> int:
                """Сколько раз клиент Альфы видел этот текст: второй заказ повторяет те же экраны."""
                return sum(text in p["text"] for p in server.sent(ALPHA, CLIENT))

            # У чата сотрудников своя подсказка команд.
            scopes = [p.get("scope", "") for p in server.method_calls(BETA, "setMyCommands")]
            assert any(str(STAFF_BETA) in scope for scope in scopes)

            # 5. Клиент Альфы на полпути. Обычная остановка завершается чисто.
            server.push_tap(ALPHA, "dish:2")
            server.push_tap(ALPHA, "checkout")
            await wait_for(lambda: alpha_count("Как вас зовут") == 2, "второй вопрос об имени в Альфе")
            await asyncio.sleep(0.5)  # чтобы подтверждение получения дошло до Telegram
            assert await app.stop() == 0

            # 6. Пока бот выключен, клиент продолжает писать.
            server.push_text(ALPHA, "Маша")
            await app.start()
            await wait_for(lambda: alpha_count("Через сколько") == 2, "обработку сообщения за время простоя")

            # 7. Аварийное убийство процесса (как при отключении питания): данные на месте.
            await asyncio.sleep(0.5)
            assert await app.stop(signal.SIGKILL) == -signal.SIGKILL
            server.push_text(ALPHA, "15")
            await app.start()
            await wait_for(lambda: alpha_count("Проверьте заказ") == 2, "экран подтверждения после падения")
            server.push_tap(ALPHA, "confirm")
            await wait_for(lambda: "Маша" in str(server.sent(ALPHA, STAFF_ALPHA)), "второй заказ в чате Альфы")
            await wait_for(lambda: alpha_count("Заказ №2 отправлен") == 1, "подтверждение клиенту")
            await asyncio.sleep(0.5)
            assert await app.stop() == 0
        finally:
            if app.process.returncode is None:
                app.process.kill()
                await app.process.wait()
            await server.stop()

        # 8. Данные лежат в разных файлах и не смешались.
        assert count_orders(home / "data" / "alpha.db") == [("Тест", 300, "declined"), ("Маша", 300, "new")]
        assert count_orders(home / "data" / "beta.db") == [("Вася <3", 300, "ready")]
        assert not (home / "data" / "broken.db").exists()

        # 9. Токены не попали в журнал.
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
        assert "Run polling" in log_text
        for secret in (ALPHA, BETA, REVOKED, ALERT):
            assert secret not in log_text

    asyncio.run(run())


def run_cli(home: Path, api_url: str, *arguments: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-B", "-m", "app", *arguments],
        cwd=ROOT,
        env={"SHAWARMA_HOME": str(home), "SHAWARMA_TELEGRAM_API": api_url, "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_check_and_chats_commands(tmp_path):
    async def run():
        server = FakeTelegramServer()
        await server.start()
        home = make_home(tmp_path)
        try:
            result = await asyncio.to_thread(run_cli, home, server.url, "check")
            assert result.returncode == 1
            assert "broken" in result.stdout and "revoked" in result.stdout
            assert "Токен неверный или отозван" in result.stdout
            assert "alpha" in result.stdout and "-1001" in result.stdout
            assert ALPHA not in result.stdout and REVOKED not in result.stdout

            # Убрали проблемные точки: всё зелёное.
            shutil.rmtree(home / "points" / "broken")
            shutil.rmtree(home / "points" / "revoked")
            result = await asyncio.to_thread(run_cli, home, server.url, "check")
            assert result.returncode == 0, result.stdout

            # Команда chats показывает id группы, куда добавлен бот.
            server.push_text(BETA, "/start@bot", chat_id=-1007, chat_type="supergroup")
            result = await asyncio.to_thread(run_cli, home, server.url, "chats", "beta")
            assert result.returncode == 0 and "-1007" in result.stdout

            # Статистика без запущенного бота и резервная копия с отправкой служебным ботом.
            result = await asyncio.to_thread(run_cli, home, server.url, "stats", "beta", "30")
            assert result.returncode == 0 and "Заказов через бота: 0" in result.stdout
            result = await asyncio.to_thread(run_cli, home, server.url, "backup", "--send")
            assert result.returncode == 0, result.stdout
            assert server.method_calls(ALERT, "sendDocument")
            assert ALPHA not in result.stdout

            # Неверный токен в файле: понятное сообщение, а не трассировка.
            (home / "points" / "beta" / "point.toml").write_text('token = "ВСТАВЬ"\n', encoding="utf-8")
            result = await asyncio.to_thread(run_cli, home, server.url, "chats", "beta")
            assert result.returncode == 1 and "неверный токен" in result.stdout
        finally:
            await server.stop()

    asyncio.run(run())


def test_no_settings_file_and_no_points_do_not_crash(tmp_path):
    async def run():
        server = FakeTelegramServer()
        await server.start()
        home = make_home(tmp_path)
        (home / "settings.toml").unlink()
        shutil.rmtree(home / "points" / "broken")
        shutil.rmtree(home / "points" / "revoked")
        app = AppProcess(home, server.url, tmp_path / "app.log")
        await app.start()
        try:
            await wait_for(lambda: ALPHA in server.polled, "запуск точки без служебного бота")
            assert await app.stop() == 0
        finally:
            if app.process.returncode is None:
                app.process.kill()
                await app.process.wait()
            await server.stop()
        assert "оповещения" in (tmp_path / "app.log").read_text(encoding="utf-8")

    asyncio.run(run())


def test_all_points_invalid_still_stops_cleanly(tmp_path):
    """Настоящий случай: при нуле рабочих точек остановка заканчивалась трассировкой."""

    async def run():
        server = FakeTelegramServer()
        await server.start()
        home = make_home(tmp_path)
        for slug in ("alpha", "beta", "revoked"):
            shutil.rmtree(home / "points" / slug)
        app = AppProcess(home, server.url, tmp_path / "app.log")
        await app.start()
        try:
            alerts = lambda: "\n".join(p["text"] for p in server.sent(ALERT, 1))
            await wait_for(lambda: "broken" in alerts(), "оповещение о пропущенной точке")
            assert await app.stop() == 0
        finally:
            if app.process.returncode is None:
                app.process.kill()
                await app.process.wait()
            await server.stop()
        assert "Traceback" not in (tmp_path / "app.log").read_text(encoding="utf-8")

    asyncio.run(run())


def test_check_names_the_service_bot_when_start_was_not_pressed(tmp_path):
    """Настоящий случай с первой проверки: /start нажат не в том боте, а check не говорил, в каком нужно."""

    async def run():
        server = FakeTelegramServer()
        await server.start()
        server.never_started.add(ALERT)
        home = make_home(tmp_path)
        shutil.rmtree(home / "points" / "broken")
        shutil.rmtree(home / "points" / "revoked")
        try:
            result = await asyncio.to_thread(run_cli, home, server.url, "check")
            alert_bot_name = f"@bot{ALERT.split(':')[0]}"
            assert result.returncode == 1
            assert alert_bot_name in result.stdout and "нажми в нём /start" in result.stdout
        finally:
            await server.stop()

    asyncio.run(run())
