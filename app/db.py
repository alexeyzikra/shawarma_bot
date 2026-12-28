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

from app.ratelimit import ORDER_CANCEL, ORDER_CREATE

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
        target TEXT NOT NULL,             -- client | staff
        chat_id INTEGER,                  -- только для клиента
        order_id INTEGER,
        text TEXT NOT NULL,
        markup TEXT                       -- кнопки в формате JSON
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
    """
    -- Все, кто писал боту в личку. Нужны для рассылок: Telegram не отдаёт
    -- список пользователей, которые когда-либо запускали бота.
    CREATE TABLE bot_users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL,
        unreachable_at INTEGER,      -- Telegram сказал, что бот заблокирован или чат недоступен
        opted_out_at INTEGER         -- клиент просил не присылать новинки и акции
    );
    CREATE INDEX bot_users_marketing ON bot_users (unreachable_at, opted_out_at);

    -- Люди из чата сотрудников. Нужны только для нахождения их ID при настройке
    -- доверенных менеджеров; тексты сообщений сюда не пишутся.
    CREATE TABLE staff_users (
        user_id INTEGER PRIMARY KEY,
        username TEXT,
        name TEXT,
        first_seen INTEGER NOT NULL,
        last_seen INTEGER NOT NULL
    );

    -- Рекламная рассылка. Получатели фиксируются на момент подтверждения.
    CREATE TABLE broadcasts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at INTEGER NOT NULL,
        created_by INTEGER NOT NULL,
        created_by_name TEXT,
        text TEXT NOT NULL,
        audience TEXT NOT NULL,              -- all | ordered | loyal
        audience_note TEXT NOT NULL,         -- понятное описание на момент запуска
        status TEXT NOT NULL,                -- queued | sending | done | cancelled
        total INTEGER NOT NULL,
        finished_at INTEGER
    );
    CREATE INDEX broadcasts_open ON broadcasts (finished_at, id);

    CREATE TABLE broadcast_targets (
        broadcast_id INTEGER NOT NULL,
        user_id INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',  -- pending | sent | unreachable | failed
        attempts INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        sent_at INTEGER,
        PRIMARY KEY (broadcast_id, user_id)
    );
    CREATE INDEX broadcast_targets_pending ON broadcast_targets (broadcast_id, status, user_id);
    """,
    """
    -- Скользящие окна защиты от спама. Счётчики ведёт каждая точка в своей
    -- базе, поэтому чужие пользователи и точки не смешиваются. Отмена заказа
    -- добавляет своё событие, но не удаляет событие создания: цикл
    -- «заказал — отменил — заказал» не обходит лимит.
    CREATE TABLE rate_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        kind TEXT NOT NULL,               -- support | order_create | order_cancel
        at INTEGER NOT NULL               -- время точки, секунды с 1970 года
    );
    CREATE INDEX rate_events_window ON rate_events (user_id, kind, at);
    """,
    """
    -- Кто, когда и какую политику конфиденциальности принял. Старые записи не
    -- меняем и не удаляем при выходе новой версии: это подтверждение согласия.
    CREATE TABLE privacy_consents (
        user_id INTEGER NOT NULL,
        url TEXT NOT NULL,
        version INTEGER NOT NULL,
        accepted_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, url, version)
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

    # --- Защита от спама: скользящие окна ---

    async def rate_check(
        self, user_id: int, kind: str, limit: int, now: int, window_seconds: int
    ) -> tuple[bool, int]:
        """Можно ли сейчас совершить действие. Второе значение — через сколько ждать."""

        def work(conn):
            with conn:
                return _rate_check(conn, user_id, kind, limit, now, window_seconds)

        return await self._run(work)

    async def rate_hit(
        self, user_id: int, kind: str, limit: int, now: int, window_seconds: int
    ) -> tuple[bool, int]:
        """Атомарно проверяет лимит и записывает событие, если он ещё не исчерпан."""

        def work(conn):
            with conn:
                allowed, retry_after = _rate_check(conn, user_id, kind, limit, now, window_seconds)
                if not allowed:
                    return False, retry_after
                _rate_add(conn, user_id, kind, now)
                return True, 0

        return await self._run(work)

    async def rate_forget(self, user_id: int, kind: str, now: int) -> None:
        """Возвращает слот после rate_hit, если действие так и не состоялось
        (например, общий лимит поддержки не дал отправить сообщение)."""

        def work(conn):
            with conn:
                conn.execute(
                    """
                    DELETE FROM rate_events WHERE id = (
                        SELECT id FROM rate_events
                        WHERE user_id = ? AND kind = ? AND at = ?
                        ORDER BY id DESC LIMIT 1
                    )
                    """,
                    (user_id, kind, now),
                )

        await self._run(work)

    async def cleanup_rate_events(self, before: int) -> int:
        """Удаляет события старше срока хранения. Возвращает, сколько удалено."""

        def work(conn):
            with conn:
                cursor = conn.execute("DELETE FROM rate_events WHERE at <= ?", (before,))
                return cursor.rowcount

        return await self._run(work)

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
        rate_limit: int | None = None,
        rate_window_seconds: int | None = None,
    ) -> int | None:
        """Заказ ещё не ушёл персоналу, поэтому его статус sending.

        Если передан rate_limit, в той же транзакции проверяется, не слишком ли
        часто этот клиент создаёт заказы. None — лимит исчерпан.
        """

        def work(conn):
            with conn:
                at = now if now is not None else int(time.time())
                if rate_limit is not None and rate_window_seconds is not None:
                    allowed, _ = _rate_check(
                        conn, user_id, ORDER_CREATE, rate_limit, at, rate_window_seconds
                    )
                    if not allowed:
                        return None
                cursor = conn.execute(
                    """
                    INSERT INTO orders
                        (created_at, user_id, username, customer_name, items, total, minutes, status, customer_label)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 'sending', ?)
                    """,
                    (
                        at,
                        user_id,
                        username,
                        customer_name,
                        json.dumps(items, ensure_ascii=False),
                        total,
                        minutes,
                        customer_label,
                    ),
                )
                # Событие пишется всегда: даже без ограничения видно, сколько
                # заказов клиент сделал, и отмена его не стирает.
                _rate_add(conn, user_id, ORDER_CREATE, at)
                return cursor.lastrowid

        return await self._run(work)

    async def cancel_order_by_client(
        self,
        order_id: int,
        user_id: int,
        now: int,
        *,
        limit: int,
        window_seconds: int,
        actor_name: str | None,
        messages: list[dict],
    ) -> tuple[str, int]:
        """Отменяет свой заказ, атомарно проверяя частоту отмен.

        Возвращает ("cancelled", 0), ("limited", секунды до повтора) или
        ("unavailable", 0), если заказ уже нельзя отменить.
        """

        def work(conn):
            with conn:
                row = conn.execute(
                    "SELECT user_id, status FROM orders WHERE id = ?", (order_id,)
                ).fetchone()
                if (
                    row is None
                    or row["user_id"] != user_id
                    or row["status"] not in ("sending", "new", "accepted")
                ):
                    return "unavailable", 0
                allowed, retry_after = _rate_check(
                    conn, user_id, ORDER_CANCEL, limit, now, window_seconds
                )
                if not allowed:
                    return "limited", retry_after
                done = _apply_transition(
                    conn,
                    order_id,
                    ("sending", "new", "accepted"),
                    "cancelled",
                    now,
                    actor_id=user_id,
                    actor_name=actor_name,
                    note=None,
                    fields=None,
                    messages=messages,
                )
                if not done:
                    return "unavailable", 0
                _rate_add(conn, user_id, ORDER_CANCEL, now)
                return "cancelled", 0

        return await self._run(work)

    async def mark_delivered(self, order_id: int, staff_message_id: int, now: int) -> None:
        """Заказ дошёл до чата сотрудников: теперь он новый, таймеры пошли."""

        def work(conn):
            with conn:
                conn.execute("UPDATE orders SET staff_message_id = ? WHERE id = ?", (staff_message_id, order_id))
                # Персонал мог успеть нажать кнопку раньше, чем сюда дошла программа.
                conn.execute("UPDATE orders SET status = 'new' WHERE id = ? AND status = 'sending'", (order_id,))
                _log_event(conn, order_id, "new", None, None, None, now)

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
            with conn:
                return _apply_transition(
                    conn,
                    order_id,
                    allowed,
                    status,
                    now,
                    actor_id=actor_id,
                    actor_name=actor_name,
                    note=note,
                    fields=fields,
                    messages=messages,
                )

        return await self._run(work)

    async def set_staff_message(self, order_id: int, message_id: int) -> None:
        def work(conn):
            with conn:
                conn.execute("UPDATE orders SET staff_message_id = ? WHERE id = ?", (message_id, order_id))

        await self._run(work)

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

    # --- Согласие с политикой конфиденциальности ---

    async def save_privacy_consent(self, user_id: int, url: str, version: int, now: int) -> None:
        """Повторное нажатие «Принимаю» не меняет дату первого согласия."""

        def work(conn):
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO privacy_consents (user_id, url, version, accepted_at) VALUES (?, ?, ?, ?)",
                    (user_id, url, version, now),
                )

        await self._run(work)

    async def privacy_consents(self, user_id: int) -> set[tuple[str, int]]:
        """Все политики, которые принял клиент: пары (ссылка, версия)."""

        def work(conn):
            rows = conn.execute("SELECT url, version FROM privacy_consents WHERE user_id = ?", (user_id,)).fetchall()
            return {(row["url"], row["version"]) for row in rows}

        return await self._run(work)

    # --- Клиенты для рассылок ---

    async def remember_client(self, user_id: int, username: str | None, now: int) -> None:
        """Запоминает, что человек писал боту. Повторное обращение делает его снова доступным."""

        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO bot_users (user_id, username, first_seen, last_seen)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        last_seen = excluded.last_seen,
                        unreachable_at = NULL
                    """,
                    (user_id, username, now, now),
                )

        await self._run(work)

    async def remember_staff(self, user_id: int, username: str | None, name: str, now: int) -> None:
        """Запоминает человека из чата сотрудников, чтобы менеджер мог найти его numeric ID."""

        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO staff_users (user_id, username, name, first_seen, last_seen)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        username = excluded.username,
                        name = excluded.name,
                        last_seen = excluded.last_seen
                    """,
                    (user_id, username, name, now, now),
                )

        await self._run(work)

    async def staff_users_list(self) -> list[dict]:
        def work(conn):
            rows = conn.execute("SELECT * FROM staff_users ORDER BY last_seen DESC, user_id").fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def marketing_opt_out(self, user_id: int, now: int) -> None:
        """Клиент просит не присылать новинки и акции."""

        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO bot_users (user_id, first_seen, last_seen, opted_out_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET
                        last_seen = excluded.last_seen,
                        opted_out_at = excluded.opted_out_at
                    """,
                    (user_id, now, now, now),
                )

        await self._run(work)

    async def marketing_opt_in(self, user_id: int) -> None:
        """Клиент передумал и снова хочет получать новинки и акции."""

        def work(conn):
            with conn:
                conn.execute("UPDATE bot_users SET opted_out_at = NULL WHERE user_id = ?", (user_id,))

        await self._run(work)

    async def marketing_opted_out(self, user_id: int) -> bool:
        """Отказался ли клиент от новинок и акций."""

        def work(conn):
            row = conn.execute(
                "SELECT 1 FROM bot_users WHERE user_id = ? AND opted_out_at IS NOT NULL", (user_id,)
            ).fetchone()
            return row is not None

        return await self._run(work)

    async def marketing_excluded_ids(self) -> set[int]:
        """Кому рассылку не шлём: отказались или Telegram уже сказал, что бот недоступен."""

        def work(conn):
            rows = conn.execute(
                "SELECT user_id FROM bot_users WHERE opted_out_at IS NOT NULL OR unreachable_at IS NOT NULL"
            ).fetchall()
            return {row[0] for row in rows}

        return await self._run(work)

    async def all_client_ids(self) -> set[int]:
        """Все, кого бот вообще знает: новые обращения, заказы и сохранённые имена."""

        def work(conn):
            rows = conn.execute(
                """
                SELECT user_id FROM bot_users
                UNION
                SELECT user_id FROM orders
                UNION
                SELECT user_id FROM customers
                """
            ).fetchall()
            return {row[0] for row in rows}

        return await self._run(work)

    async def successful_order_stats(self) -> list[dict]:
        """По каждому клиенту: сколько успешных заказов, на какую сумму и когда последний.

        Успешный заказ — принятый, готовый или выданный. Отмены, отказы, автоотмены
        и неявки в лояльность не входят.
        """

        def work(conn):
            rows = conn.execute(
                """
                SELECT
                    user_id,
                    COUNT(*) AS orders_count,
                    COALESCE(SUM(total), 0) AS total_sum,
                    MAX(created_at) AS last_order
                FROM orders
                WHERE status IN ('accepted', 'ready', 'done')
                GROUP BY user_id
                """
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def marketing_unreachable(self, user_id: int, now: int) -> None:
        """Запоминает, что Telegram не дал отправить этому человеку сообщение."""

        def work(conn):
            with conn:
                conn.execute(
                    """
                    INSERT INTO bot_users (user_id, first_seen, last_seen, unreachable_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET unreachable_at = excluded.unreachable_at
                    """,
                    (user_id, now, now, now),
                )

        await self._run(work)

    # --- Рассылки ---

    async def create_broadcast(
        self,
        *,
        created_at: int,
        created_by: int,
        created_by_name: str,
        text: str,
        audience: str,
        audience_note: str,
        user_ids: list[int],
    ) -> int:
        """Создаёт рассылку и сразу фиксирует её получателей."""
        user_ids = list(dict.fromkeys(user_ids))
        if not user_ids:
            raise ValueError("у рассылки нет получателей")

        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    INSERT INTO broadcasts
                        (created_at, created_by, created_by_name, text, audience, audience_note, status, total)
                    VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                    """,
                    (created_at, created_by, created_by_name, text, audience, audience_note, len(user_ids)),
                )
                broadcast_id = cursor.lastrowid
                conn.executemany(
                    "INSERT INTO broadcast_targets (broadcast_id, user_id) VALUES (?, ?)",
                    [(broadcast_id, user_id) for user_id in user_ids],
                )
                return broadcast_id

        return await self._run(work)

    async def get_broadcast(self, broadcast_id: int) -> dict | None:
        def work(conn):
            row = conn.execute("SELECT * FROM broadcasts WHERE id = ?", (broadcast_id,)).fetchone()
            return dict(row) if row else None

        return await self._run(work)

    async def unfinished_broadcast(self) -> dict | None:
        """Самая старая незавершённая рассылка: её и продолжает фоновый отправитель."""

        def work(conn):
            row = conn.execute(
                "SELECT * FROM broadcasts WHERE finished_at IS NULL ORDER BY id LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

        return await self._run(work)

    async def start_broadcast(self, broadcast_id: int) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    "UPDATE broadcasts SET status = 'sending' WHERE id = ? AND status = 'queued'",
                    (broadcast_id,),
                )

        await self._run(work)

    async def pending_broadcast_targets(self, broadcast_id: int, limit: int = 20) -> list[dict]:
        def work(conn):
            rows = conn.execute(
                """
                SELECT user_id, attempts
                FROM broadcast_targets
                WHERE broadcast_id = ? AND status = 'pending'
                ORDER BY user_id
                LIMIT ?
                """,
                (broadcast_id, limit),
            ).fetchall()
            return [dict(row) for row in rows]

        return await self._run(work)

    async def mark_target_sent(self, broadcast_id: int, user_id: int, now: int) -> None:
        def work(conn):
            with conn:
                conn.execute(
                    """
                    UPDATE broadcast_targets
                    SET status = 'sent', sent_at = ?, error = NULL, attempts = attempts + 1
                    WHERE broadcast_id = ? AND user_id = ? AND status = 'pending'
                    """,
                    (now, broadcast_id, user_id),
                )

        await self._run(work)

    async def mark_target_failed(self, broadcast_id: int, user_id: int, status: str, error: str) -> None:
        if status not in ("unreachable", "failed"):
            raise ValueError(f"неверный статус получателя: {status}")

        def work(conn):
            with conn:
                conn.execute(
                    """
                    UPDATE broadcast_targets
                    SET status = ?, error = ?, attempts = attempts + 1
                    WHERE broadcast_id = ? AND user_id = ? AND status = 'pending'
                    """,
                    (status, error[:300], broadcast_id, user_id),
                )

        await self._run(work)

    async def cancel_broadcast(self, broadcast_id: int) -> bool:
        """Останавливает ещё не законченную рассылку. False — она уже завершена."""

        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE broadcasts
                    SET status = 'cancelled'
                    WHERE id = ? AND finished_at IS NULL AND status IN ('queued', 'sending')
                    """,
                    (broadcast_id,),
                )
                return cursor.rowcount > 0

        return await self._run(work)

    async def complete_broadcast(self, broadcast_id: int, now: int) -> bool:
        """Все получатели обработаны. False — рассылку уже остановили или завершили."""

        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE broadcasts
                    SET status = 'done', finished_at = ?
                    WHERE id = ? AND finished_at IS NULL AND status IN ('queued', 'sending')
                    """,
                    (now, broadcast_id),
                )
                return cursor.rowcount > 0

        return await self._run(work)

    async def close_cancelled_broadcast(self, broadcast_id: int, now: int) -> bool:
        """Останавливаемая рассылка дошла до фонового отправителя и получила итог."""

        def work(conn):
            with conn:
                cursor = conn.execute(
                    """
                    UPDATE broadcasts
                    SET finished_at = ?
                    WHERE id = ? AND finished_at IS NULL AND status = 'cancelled'
                    """,
                    (now, broadcast_id),
                )
                return cursor.rowcount > 0

        return await self._run(work)

    async def broadcast_counts(self, broadcast_id: int) -> dict[str, int]:
        def work(conn):
            rows = conn.execute(
                "SELECT status, COUNT(*) FROM broadcast_targets WHERE broadcast_id = ? GROUP BY status",
                (broadcast_id,),
            ).fetchall()
            return {row[0]: row[1] for row in rows}

        return await self._run(work)

    # --- Очередь исходящих сообщений ---

    async def enqueue(self, messages: list[dict], now: int) -> None:
        def work(conn):
            with conn:
                _enqueue(conn, messages, now)

        await self._run(work)

    async def outbox_pending(self, limit: int = 100) -> list[dict]:
        """Сначала клиенты, потом персонал. Внутри каждой группы порядок сохраняется.

        Если чат сотрудников сломан, его сообщения копятся, но не должны мешать клиентам.
        """

        def work(conn):
            rows = conn.execute(
                """
                SELECT * FROM outbox
                ORDER BY CASE target WHEN 'client' THEN 0 ELSE 1 END, id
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


def _apply_transition(
    conn,
    order_id: int,
    allowed: tuple[str, ...],
    status: str,
    now: int,
    *,
    actor_id: int | None,
    actor_name: str | None,
    note: str | None,
    fields: dict | None,
    messages: list[dict] | None,
) -> bool:
    """Общая часть смены статуса: вызывается уже внутри транзакции."""
    columns = {"status": status, "status_by": actor_name, "status_note": note, **(fields or {})}
    assignments = ", ".join(f"{name} = ?" for name in columns)
    marks = ",".join("?" * len(allowed))
    cursor = conn.execute(
        f"UPDATE orders SET {assignments} WHERE id = ? AND status IN ({marks})",
        (*columns.values(), order_id, *allowed),
    )
    if cursor.rowcount == 0:
        return False
    _log_event(conn, order_id, status, actor_id, actor_name, note, now)
    _enqueue(conn, messages or [], now)
    return True


def _rate_window(conn, user_id: int, kind: str, now: int, window_seconds: int) -> tuple[int, int | None]:
    """(сколько событий в окне, время самого старого из них)."""
    row = conn.execute(
        """
        SELECT COUNT(*), MIN(at) FROM rate_events
        WHERE user_id = ? AND kind = ? AND at > ? AND at <= ?
        """,
        (user_id, kind, now - window_seconds, now),
    ).fetchone()
    return row[0], row[1]


def _rate_check(
    conn, user_id: int, kind: str, limit: int, now: int, window_seconds: int
) -> tuple[bool, int]:
    """Проверяет лимит и заодно убирает давно истёкшие события этого клиента."""
    conn.execute(
        "DELETE FROM rate_events WHERE user_id = ? AND kind = ? AND at <= ?",
        (user_id, kind, now - window_seconds),
    )
    count, oldest = _rate_window(conn, user_id, kind, now, window_seconds)
    if count < limit:
        return True, 0
    # Когда самое старое событие выйдет из окна, счётчик уменьшится.
    retry_after = int(oldest + window_seconds - now) if oldest is not None else window_seconds
    return False, max(1, retry_after)


def _rate_add(conn, user_id: int, kind: str, now: int) -> None:
    conn.execute(
        "INSERT INTO rate_events (user_id, kind, at) VALUES (?, ?, ?)",
        (user_id, kind, now),
    )


def _enqueue(conn, messages: list[dict], now: int) -> None:
    conn.executemany(
        """
        INSERT INTO outbox (created_at, target, chat_id, order_id, text, markup)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (
                now,
                message["target"],
                message.get("chat_id"),
                message.get("order_id"),
                message["text"],
                message.get("markup"),
            )
            for message in messages
        ],
    )
