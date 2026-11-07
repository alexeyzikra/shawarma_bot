"""Хранилище шагов оформления и корзин в базе точки.

По умолчанию aiogram держит их в оперативной памяти, и любой перезапуск
(а он нужен при каждом добавлении точки) сбрасывал бы заказы всем клиентам
всех точек. Здесь те же четыре операции, но данные лежат в SQLite.
"""

from typing import Any, Mapping

from aiogram.fsm.state import State
from aiogram.fsm.storage.base import BaseStorage, DefaultKeyBuilder, StateType, StorageKey

from app.db import Database


class SqliteStorage(BaseStorage):
    def __init__(self, db: Database) -> None:
        self._db = db
        self._keys = DefaultKeyBuilder(with_destiny=True)

    async def set_state(self, key: StorageKey, state: StateType = None) -> None:
        value = state.state if isinstance(state, State) else state
        await self._db.fsm_set_state(self._keys.build(key), value)

    async def get_state(self, key: StorageKey) -> str | None:
        state, _ = await self._db.fsm_get(self._keys.build(key))
        return state

    async def set_data(self, key: StorageKey, data: Mapping[str, Any]) -> None:
        await self._db.fsm_set_data(self._keys.build(key), dict(data))

    async def get_data(self, key: StorageKey) -> dict[str, Any]:
        _, data = await self._db.fsm_get(self._keys.build(key))
        return data

    async def close(self) -> None:
        # Базой владеет точка, закрывать её здесь не нужно.
        pass
