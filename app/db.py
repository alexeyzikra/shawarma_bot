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

    # --- Заказы ---

    async def create_order(
        self,
        user_id: int,
        username: str | None,
        customer_name: str,
        items: list[dict],
        total: int,
        minutes: int,
    ) -> int:
        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO orders (created_at, user_id, username, customer_name, items, total, minutes, status)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'new')
                    """,
                    (
                        int(time.time()),
                        user_id,
                        username,
                        customer_name,
                        json.dumps(items, ensure_ascii=False),
                        total,
                        minutes,
                    ),
                )
                return cursor.lastrowid

        return await self._run(work)

    async def set_order_status(self, order_id: int, status: str) -> None:
        def work(conn):
            with conn:
                conn.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))

        await self._run(work)

    async def list_orders(self) -> list[dict]:
        def work(conn):
            rows = conn.execute(
                "SELECT id, user_id, customer_name, items, total, minutes, status FROM orders ORDER BY id"
            ).fetchall()
            keys = ("id", "user_id", "customer_name", "items", "total", "minutes", "status")
            return [dict(zip(keys, row)) for row in rows]

        return await self._run(work)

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
