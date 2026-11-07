"""База данных одной точки. У каждой точки свой файл data/<точка>.db.

Поэтому в таблицах нет колонки point_id: забыть условие WHERE и показать
чужие заказы физически невозможно.

Почему запросы идут через отдельный поток. Обычный sqlite3 "блокирует"
программу на время запроса. Все боты живут в одном процессе, и если запрос
одной точки завис бы (например, файл занят), встали бы все. Поэтому у каждой
базы свой поток, а основная программа просто ждёт ответа, не мешая остальным.

Как читать методы: каждый описывает маленькую функцию work(conn), которая
целиком выполняется в потоке базы. `with conn:` означает транзакцию: либо
запишется всё, либо, при ошибке, ничего.
"""

import asyncio
import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Изменения схемы базы. Каждая строка — новая версия, старые строки не меняем.
# При запуске к базе каждой точки автоматически применяются недостающие версии.
MIGRATIONS = [
    """
    CREATE TABLE orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at INTEGER NOT NULL,      -- время UTC, секунды с 1970 года
        user_id INTEGER NOT NULL,
        username TEXT,
        customer_name TEXT NOT NULL,
        items TEXT NOT NULL,              -- состав заказа в формате JSON
        total INTEGER NOT NULL,           -- копейки
        minutes INTEGER NOT NULL,
        status TEXT NOT NULL              -- new | undelivered
    );
    CREATE INDEX orders_user ON orders (user_id);

    CREATE TABLE customers (
        user_id INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    );

    -- Шаг оформления и корзина клиента. Хранятся здесь, а не в памяти,
    -- чтобы перезапуск бота никому не сбрасывал заказ.
    CREATE TABLE fsm (
        key TEXT PRIMARY KEY,
        state TEXT,
        data TEXT NOT NULL DEFAULT '{}',
        updated_at INTEGER NOT NULL
    );

    CREATE TABLE settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    """,
    """
    -- Заказы первой версии никто не обрабатывал кнопками: считаем их закрытыми.
    UPDATE orders SET status = 'done' WHERE status = 'new';

    ALTER TABLE orders ADD COLUMN staff_message_id INTEGER;
    ALTER TABLE orders ADD COLUMN manager_message_id INTEGER;
    ALTER TABLE orders ADD COLUMN customer_label TEXT;      -- «новый клиент» или число заказов на момент заказа
    ALTER TABLE orders ADD COLUMN status_by TEXT;           -- кто последним менял статус
    ALTER TABLE orders ADD COLUMN status_note TEXT;         -- причина отказа и подобное
    ALTER TABLE orders ADD COLUMN accepted_at INTEGER;
    ALTER TABLE orders ADD COLUMN ready_by INTEGER;         -- к какому времени обещали приготовить
    ALTER TABLE orders ADD COLUMN pickup_at INTEGER;        -- с какого момента можно отметить неявку
    ALTER TABLE orders ADD COLUMN ready_at INTEGER;
    ALTER TABLE orders ADD COLUMN closed_at INTEGER;
    ALTER TABLE orders ADD COLUMN no_show_at INTEGER;
    ALTER TABLE orders ADD COLUMN reminders_sent INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX orders_status ON orders (status);

    -- Журнал действий. Записи только добавляются: это след для проверки «мимо кассы».
    CREATE TABLE order_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL,
        at INTEGER NOT NULL,
        status TEXT NOT NULL,
        actor_id INTEGER,
        actor_name TEXT,
        note TEXT
    );

    -- Очередь исходящих сообщений. Смена статуса и сообщения о ней пишутся одной
    -- транзакцией, поэтому сбой сети или перезапуск не теряют уведомления.
    CREATE TABLE outbox (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at INTEGER NOT NULL,
        target TEXT NOT NULL,             -- client | staff | manager
        chat_id INTEGER,                  -- только для клиента
        order_id INTEGER,
        kind TEXT NOT NULL DEFAULT '',    -- manager_copy: копия заказа, её id запоминаем
        text TEXT NOT NULL,
        markup TEXT,                      -- кнопки в формате JSON
        silent INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE stop_list (
        item TEXT PRIMARY KEY,            -- dish:1, size:1:0 или extra:2
        stopped_at INTEGER NOT NULL,
        stopped_by TEXT
    );

    -- Менеджер снял блокировку: неявки раньше этого момента больше не считаются.
    CREATE TABLE forgiven (
        user_id INTEGER PRIMARY KEY,
        at INTEGER NOT NULL
    );
    """,
]

# Корзины, которых не трогали дольше этого срока, удаляются при запуске.
FSM_MAX_AGE_SECONDS = 7 * 24 * 3600


class Database:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._executor: ThreadPoolExecutor | None = None
        self._conn: sqlite3.Connection | None = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    async def _run(self, work):
        """Выполняет work(conn) в потоке этой базы."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, work, self._conn)

    async def open(self) -> None:
        if self.is_open:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"db-{self.path.stem}")
        loop = asyncio.get_running_loop()
        try:
            self._conn = await loop.run_in_executor(self._executor, self._connect_and_migrate)
        except BaseException:
            self._executor.shutdown(wait=False)
            self._executor = None
            raise

    def _connect_and_migrate(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row  # строки можно читать по именам колонок
        try:
            # WAL: чтение не мешает записи, резервную копию можно снимать на ходу.
            conn.execute("PRAGMA journal_mode=WAL")
            # FULL: подтверждённый заказ не пропадёт при отключении питания.
            conn.execute("PRAGMA synchronous=FULL")
            self._migrate(conn)
            cutoff = int(time.time()) - FSM_MAX_AGE_SECONDS
            with conn:
                conn.execute("DELETE FROM fsm WHERE updated_at < ?", (cutoff,))
        except BaseException:
            conn.close()
            raise
        return conn

    def _migrate(self, conn: sqlite3.Connection) -> None:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(
                f"база {self.path.name} новее программы (версия {version}, "
                f"программа знает {len(MIGRATIONS)}): откатился на старый код?"
            )
        if version == len(MIGRATIONS):
            return
        if version > 0:
            # Перед изменением существующей базы сохраняем копию.
            backup_path = self.path.with_name(f"{self.path.stem}.before-v{version + 1}.db")
            with sqlite3.connect(backup_path) as backup:
                conn.backup(backup)
            backup.close()
        for number, script in enumerate(MIGRATIONS[version:], start=version + 1):
            try:
                conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version={number};\nCOMMIT;")
            except BaseException:
                conn.rollback()
                raise

    async def close(self) -> None:
        if not self.is_open:
            return

        def work(conn: sqlite3.Connection) -> None:
            conn.close()

        await self._run(work)
        self._executor.shutdown(wait=True)
        self._conn = None
        self._executor = None

    # --- Клиенты ---

    async def get_saved_name(self, user_id: int) -> str | None:
        def work(conn):
            row = conn.execute("SELECT name FROM customers WHERE user_id = ?", (user_id,)).fetchone()
            return row[0] if row else None

        return await self._run(work)

    async def save_customer_name(self, user_id: int, name: str) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO customers (user_id, name, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at
                    """,
                    (user_id, name, int(time.time())),
                )

        await self._run(work)

    async def customer_summary(self, user_id: int) -> dict:
        """Для персонала: сколько раз клиент получал заказы и сколько раз не пришёл."""

        def work(conn):
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(status IN ('accepted', 'ready', 'done')), 0) AS completed,
                    COALESCE(SUM(status = 'no_show'), 0) AS no_shows
                FROM orders WHERE user_id = ?
                """,
                (user_id,),
            ).fetchone()
            return dict(row)

        return await self._run(work)

    async def has_completed_order(self, user_id: int, now: int) -> bool:
        """Был ли заказ, который клиент реально забрал (срок прошёл, неявку не отметили)."""

        def work(conn):
            row = conn.execute(
                """
                SELECT 1 FROM orders
                WHERE user_id = ? AND (status = 'done' OR (status IN ('accepted', 'ready') AND pickup_at <= ?))
                LIMIT 1
                """,
                (user_id, now),
            ).fetchone()
            return row is not None

        return await self._run(work)

    async def active_orders_count(self, user_id: int, now: int) -> int:
        def work(conn):
            return conn.execute(
                """
                SELECT COUNT(*) FROM orders
                WHERE user_id = ?
                  AND (status IN ('sending', 'new') OR (status IN ('accepted', 'ready') AND pickup_at > ?))
                """,
                (user_id, now),
            ).fetchone()[0]

        return await self._run(work)

    async def no_show_times(self, user_id: int) -> list[int]:
        """Моменты неявок клиента, которые ещё считаются (после прощения менеджером)."""

        def work(conn):
            row = conn.execute("SELECT at FROM forgiven WHERE user_id = ?", (user_id,)).fetchone()
            forgiven_at = row[0] if row else 0
            rows = conn.execute(
                "SELECT no_show_at FROM orders WHERE user_id = ? AND status = 'no_show' AND no_show_at > ? "
                "ORDER BY no_show_at",
                (user_id, forgiven_at),
            ).fetchall()
            return [row[0] for row in rows]

        return await self._run(work)

    async def users_with_no_shows(self) -> list[dict]:
        def work(conn):
            rows = conn.execute(
                """
                SELECT user_id, MAX(customer_name) AS name, MAX(username) AS username
                FROM orders WHERE status = 'no_show' GROUP BY user_id
                """
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def forgive(self, user_id: int, now: int) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    "INSERT INTO forgiven (user_id, at) VALUES (?, ?) "
                    "ON CONFLICT(user_id) DO UPDATE SET at = excluded.at",
                    (user_id, now),
                )

        await self._run(work)

    # --- Заказы ---

    async def create_order(
        self,
        user_id: int,
        username: str | None,
        customer_name: str,
        items: list[dict],
        total: int,
        minutes: int,
        customer_label: str | None = None,
        now: int | None = None,
    ) -> int:
        """Заказ ещё не ушёл персоналу, поэтому его статус sending."""

        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO orders
                        (created_at, user_id, username, customer_name, items, total, minutes, status, customer_label)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'sending', ?)
                    """,
                    (
                        now if now is not None else int(time.time()),
                        user_id,
                        username,
                        customer_name,
                        json.dumps(items, ensure_ascii=False),
                        total,
                        minutes,
                        customer_label,
                    ),
                )
                return cursor.lastrowid

        return await self._run(work)

    async def mark_delivered(self, order_id: int, staff_message_id: int, messages: list[dict], now: int) -> None:
        """Заказ дошёл до чата сотрудников: теперь он новый, таймеры пошли."""

        def work(conn):
            with conn:
                conn.execute("UPDATE orders SET staff_message_id = ? WHERE id = ?", (staff_message_id, order_id))
                # Персонал мог успеть нажать кнопку раньше, чем сюда дошла программа.
                conn.execute("UPDATE orders SET status = 'new' WHERE id = ? AND status = 'sending'", (order_id,))
                _log_event(conn, order_id, "new", None, None, None, now)
                _enqueue(conn, messages, now)

        await self._run(work)

    async def get_order(self, order_id: int) -> dict | None:
        def work(conn):
            row = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

        return await self._run(work)

    async def list_orders(self, statuses: tuple[str, ...] | None = None) -> list[dict]:
        def work(conn):
            if statuses is None:
                rows = conn.execute("SELECT * FROM orders ORDER BY id").fetchall()
            else:
                marks = ",".join("?" * len(statuses))
                rows = conn.execute(
                    f"SELECT * FROM orders WHERE status IN ({marks}) ORDER BY id", statuses
                ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def order_events(self, order_id: int) -> list[dict]:
        def work(conn):
            rows = conn.execute("SELECT * FROM order_events WHERE order_id = ? ORDER BY id", (order_id,)).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def transition(
        self,
        order_id: int,
        allowed: tuple[str, ...],
        status: str,
        now: int,
        actor_id: int | None = None,
        actor_name: str | None = None,
        note: str | None = None,
        fields: dict | None = None,
        messages: list[dict] | None = None,
    ) -> bool:
        """Меняет статус, только если заказ всё ещё в одном из разрешённых статусов.

        Вернёт False, если заказ уже изменили: например, один сотрудник нажал
        «Принять», а другой в ту же секунду «Не могу». Сработает первое нажатие.
        Изменение, запись в журнал и сообщения сохраняются одной транзакцией.
        Имена колонок в fields задаёт только наш код, от клиента они не приходят.
        """

        def work(conn):
            columns = {"status": status, "status_by": actor_name, "status_note": note, **(fields or {})}
            assignments = ", ".join(f"{name} = ?" for name in columns)
            marks = ",".join("?" * len(allowed))
            with conn:
                cursor = conn.execute(
                    f"UPDATE orders SET {assignments} WHERE id = ? AND status IN ({marks})",
                    (*columns.values(), order_id, *allowed),
                )
                if cursor.rowcount == 0:
                    return False
                _log_event(conn, order_id, status, actor_id, actor_name, note, now)
                _enqueue(conn, messages or [], now)
                return True

        return await self._run(work)

    async def record_reminder(self, order_id: int, number: int, messages: list[dict], now: int) -> None:
        def work(conn):
            with conn:
                cursor = conn.execute(
                    "UPDATE orders SET reminders_sent = ? WHERE id = ? AND status = 'new' AND reminders_sent < ?",
                    (number, order_id, number),
                )
                if cursor.rowcount:
                    _enqueue(conn, messages, now)

        await self._run(work)

    # --- Очередь исходящих сообщений ---

    async def enqueue(self, messages: list[dict], now: int) -> None:
        def work(conn):
            with conn:
                _enqueue(conn, messages, now)

        await self._run(work)

    async def outbox_pending(self, limit: int = 100) -> list[dict]:
        """Сначала клиенты, потом персонал, потом менеджер. Внутри каждой группы порядок сохраняется.

        Если чат менеджера сломан, его сообщения копятся, но не должны мешать клиентам.
        """

        def work(conn):
            rows = conn.execute(
                """
                SELECT * FROM outbox
                ORDER BY CASE target WHEN 'client' THEN 0 WHEN 'staff' THEN 1 ELSE 2 END, id
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def outbox_delete(self, message_id: int) -> None:
        def work(conn):
            with conn:
                conn.execute("DELETE FROM outbox WHERE id = ?", (message_id,))

        await self._run(work)

    async def set_manager_message(self, order_id: int, message_id: int) -> None:
        def work(conn):
            with conn:
                conn.execute("UPDATE orders SET manager_message_id = ? WHERE id = ?", (message_id, order_id))

        await self._run(work)

    # --- Стоп-лист ---

    async def stopped_items(self) -> set[str]:
        def work(conn):
            return {row[0] for row in conn.execute("SELECT item FROM stop_list").fetchall()}

        return await self._run(work)

    async def stop_add(self, items: list[str], by: str | None, now: int) -> None:
        def work(conn):
            with conn:
                conn.executemany(
                    "INSERT OR IGNORE INTO stop_list (item, stopped_at, stopped_by) VALUES (?, ?, ?)",
                    [(item, now, by) for item in items],
                )

        await self._run(work)

    async def stop_remove(self, items: list[str]) -> None:
        def work(conn):
            with conn:
                conn.executemany("DELETE FROM stop_list WHERE item = ?", [(item,) for item in items])

        await self._run(work)

    async def stop_clear(self) -> None:
        def work(conn):
            with conn:
                conn.execute("DELETE FROM stop_list")

        await self._run(work)

    # --- Служебные значения ---

    async def get_setting(self, key: str) -> str | None:
        def work(conn):
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
            return row[0] if row else None

        return await self._run(work)

    async def set_setting(self, key: str, value: str) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, value),
                )

        await self._run(work)

    # --- Шаг оформления и корзина (используется в storage.py) ---

    async def fsm_get(self, key: str) -> tuple[str | None, dict]:
        def work(conn):
            row = conn.execute("SELECT state, data FROM fsm WHERE key = ?", (key,)).fetchone()
            return (row[0], json.loads(row[1])) if row else (None, {})

        return await self._run(work)

    async def fsm_set_state(self, key: str, state: str | None) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO fsm (key, state, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET state = excluded.state, updated_at = excluded.updated_at
                    """,
                    (key, state, int(time.time())),
                )

        await self._run(work)

    async def fsm_set_data(self, key: str, data: dict) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO fsm (key, data, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET data = excluded.data, updated_at = excluded.updated_at
                    """,
                    (key, json.dumps(data, ensure_ascii=False), int(time.time())),
                )

        await self._run(work)


def _log_event(conn, order_id, status, actor_id, actor_name, note, now) -> None:
    conn.execute(
        "INSERT INTO order_events (order_id, at, status, actor_id, actor_name, note) VALUES (?, ?, ?, ?, ?, ?)",
        (order_id, now, status, actor_id, actor_name, note),
    )


def _enqueue(conn, messages: list[dict], now: int) -> None:
    conn.executemany(
        """
        INSERT INTO outbox (created_at, target, chat_id, order_id, kind, text, markup, silent)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                now,
                message["target"],
                message.get("chat_id"),
                message.get("order_id"),
                message.get("kind", ""),
                message["text"],
                message.get("markup"),
                int(message.get("silent", False)),
            )
            for message in messages
        ],
    )
