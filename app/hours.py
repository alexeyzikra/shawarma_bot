"""Часы работы точки. Умеет работать через полночь: "18:00-02:00"."""

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, tzinfo

from app.menu import ConfigError

DAY_NAMES = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
CLOSED = "closed"
_RANGE = re.compile(r"^(\d{1,2}):(\d{2})-(\d{1,2}):(\d{2})$")


def _parse_range(text: str, where: str) -> tuple[int, int] | None:
    """Строка "10:00-22:00" превращается в минуты от начала дня: (600, 1320)."""
    if text == CLOSED:
        return None
    match = _RANGE.match(text) if isinstance(text, str) else None
    if not match:
        raise ConfigError(f'{where}: часы нужно писать так: "10:00-22:00" или "closed", а указано {text!r}')
    open_hour, open_minute, close_hour, close_minute = (int(part) for part in match.groups())
    if open_hour > 23 or open_minute > 59 or close_minute > 59 or close_hour > 24 or (close_hour == 24 and close_minute):
        raise ConfigError(f"{where}: неверное время {text!r}")
    start, end = open_hour * 60 + open_minute, close_hour * 60 + close_minute
    if end <= start:
        end += 24 * 60  # закрывается уже на следующий день
    return start, end


@dataclass(frozen=True)
class Schedule:
    days: tuple[tuple[int, int] | None, ...]  # понедельник ... воскресенье

    def _period(self, day: date, tz: tzinfo) -> tuple[datetime, datetime] | None:
        interval = self.days[day.weekday()]
        if interval is None:
            return None
        midnight = datetime.combine(day, time(0), tz)
        return midnight + timedelta(minutes=interval[0]), midnight + timedelta(minutes=interval[1])

    def close_time(self, now: datetime) -> datetime | None:
        """Когда закроется точка. None — сейчас закрыта."""
        tz = now.tzinfo
        for offset in (-1, 0):
            day = now.date() + timedelta(days=offset)
            period = self._period(day, tz)
            if period and period[0] <= now < period[1]:
                end = period[1]
                # Круглосуточный режим: следующий день начинается ровно там, где закончился этот.
                for extra in range(1, 8):
                    following = self._period(day + timedelta(days=extra), tz)
                    if following is None or following[0] != end:
                        break
                    end = following[1]
                return end
        return None

    def next_open(self, now: datetime) -> datetime | None:
        """Когда точка откроется в следующий раз. None — в расписании нет рабочих дней."""
        for offset in range(0, 8):
            period = self._period(now.date() + timedelta(days=offset), now.tzinfo)
            if period and period[0] > now:
                return period[0]
        return None

    def opening_today(self, now: datetime) -> datetime | None:
        """Во сколько точка открылась сегодня. Нужно для утреннего напоминания."""
        period = self._period(now.date(), now.tzinfo)
        return period[0] if period else None


def parse_schedule(raw) -> Schedule:
    if not isinstance(raw, dict) or not raw:
        raise ConfigError('point.toml: нет раздела [hours], например default = "10:00-22:00"')
    unknown = set(raw) - set(DAY_NAMES) - {"default"}
    if unknown:
        raise ConfigError(f"point.toml, [hours]: неизвестные поля {sorted(unknown)}")
    default = raw.get("default")
    days = []
    for name in DAY_NAMES:
        value = raw.get(name, default)
        if value is None:
            raise ConfigError(f"point.toml, [hours]: нет часов для {name} и не указан default")
        days.append(_parse_range(value, f"[hours] {name}"))
    if not any(days):
        raise ConfigError("point.toml, [hours]: нет ни одного рабочего дня")
    return Schedule(days=tuple(days))


def describe_moment(moment: datetime, now: datetime) -> str:
    """Понятная клиенту подпись: "сегодня в 10:00", "завтра в 10:00", "15.11 в 10:00"."""
    days = (moment.date() - now.date()).days
    clock = moment.strftime("%H:%M")
    if days == 0:
        return f"сегодня в {clock}"
    if days == 1:
        return f"завтра в {clock}"
    return f"{moment.strftime('%d.%m')} в {clock}"
