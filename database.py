# Простое хранение заказов в SQLite (обычный файл orders.db рядом с ботом).
# Никаких внешних серверов баз данных не нужно.

import sqlite3
from datetime import datetime

DB_PATH = "orders.db"


def init_db() -> None:
    """Создаёт таблицу orders, если её ещё нет. Вызывается один раз при запуске бота."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS orders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            username TEXT,
            customer_name TEXT NOT NULL,
            items TEXT NOT NULL,
            total_price REAL NOT NULL,
            minutes INTEGER NOT NULL
        )
        """
    )
    # Последнее введённое имя клиента — чтобы при следующем заказе не спрашивать заново.
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS customer_names (
            user_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()


def get_saved_name(user_id: int) -> str | None:
    """Возвращает имя, сохранённое для этого клиента с прошлого заказа (или None, если его ещё не было)."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("SELECT name FROM customer_names WHERE user_id = ?", (user_id,))
    row = cur.fetchone()
    conn.close()
    return row[0] if row else None


def save_customer_name(user_id: int, name: str) -> None:
    """Запоминает (или перезаписывает) имя клиента для будущих заказов."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO customer_names (user_id, name, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(user_id) DO UPDATE SET name = excluded.name, updated_at = excluded.updated_at
        """,
        (user_id, name, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    conn.commit()
    conn.close()


def save_order(
    user_id: int,
    username: str,
    customer_name: str,
    items_text: str,
    total_price: float,
    minutes: int,
) -> None:
    """Сохраняет один подтверждённый заказ в базу данных."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT INTO orders (created_at, user_id, username, customer_name, items, total_price, minutes)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            user_id,
            username,
            customer_name,
            items_text,
            total_price,
            minutes,
        ),
    )
    conn.commit()
    conn.close()
