"""Настройка журнала. Токены в журнал попасть не должны, даже внутри текста ошибок."""

import logging
import re

TOKEN_IN_TEXT = re.compile(r"\d{5,}:[A-Za-z0-9_-]{30,}")


def mask_tokens(text: str) -> str:
    return TOKEN_IN_TEXT.sub("<ТОКЕН СКРЫТ>", text)


class MaskingFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return mask_tokens(super().format(record))


def setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(MaskingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    # Подробности каждого запроса не нужны и засоряли бы журнал.
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
