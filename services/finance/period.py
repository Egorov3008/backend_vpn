"""Период финансового отчёта: произвольные даты в часовом поясе админа.

В отличие от ``MonthPeriod`` (жёстко календарный месяц) здесь ``from``/``to``
задаёт админ, а ``granularity`` определяет шаг ряда. Сравнение с прошлым
периодом — такой же по длине календарный отрезок непосредственно перед ``start``.
"""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

Granularity = Literal["day", "week", "month"]

# Глубина API ЮKassa — 3 года; дальше финансовые поля не синхронизировать.
# 1096, а не 1095: три календарных года включают 29 февраля високосного года.
MAX_DAYS = 1096
# Ряд по дням длиннее года — это гигантский JSON; для длинных периодов нужен week/month.
MAX_DAILY_DAYS = 366

# Интервал бакета подставляется в SQL как литерал: значение берётся только
# из этого словаря, пользовательский ввод в запрос не попадает.
_BUCKET_INTERVAL = {"day": "1 day", "week": "1 week", "month": "1 month"}


class InvalidFinancePeriod(ValueError):
    """Некорректные даты, шаг группировки или часовой пояс."""


@dataclass(frozen=True)
class FinancePeriod:
    """``[start, end)`` в поясе ``tz`` и прошлый отрезок той же длины.

    ``date_from``/``date_to`` — календарные даты включительно; ``start`` — полночь
    ``date_from``, ``end`` — полночь дня после ``date_to`` (эксклюзивно).
    """

    tz: str
    date_from: date
    date_to: date
    start: datetime
    end: datetime
    granularity: Granularity
    prev_start: datetime
    prev_end: datetime

    @classmethod
    def build(
        cls,
        date_from: date,
        date_to: date,
        tz: str,
        granularity: Granularity = "day",
    ) -> "FinancePeriod":
        try:
            zone = ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError) as e:
            raise InvalidFinancePeriod(f"Неизвестный часовой пояс: {tz}") from e

        if granularity not in _BUCKET_INTERVAL:
            raise InvalidFinancePeriod("granularity должен быть day, week или month")
        if date_from > date_to:
            raise InvalidFinancePeriod("from не может быть позже to")

        days = (date_to - date_from).days + 1
        if days > MAX_DAYS:
            raise InvalidFinancePeriod(f"Период больше {MAX_DAYS} дней (3 года)")
        if granularity == "day" and days > MAX_DAILY_DAYS:
            raise InvalidFinancePeriod(
                f"Ряд по дням — не больше {MAX_DAILY_DAYS} дней; для длинного периода выберите week или month"
            )

        def midnight(d: date) -> datetime:
            return datetime.combine(d, time.min, tzinfo=zone)

        try:
            start = midnight(date_from)
            end = midnight(date_to + timedelta(days=1))
            prev_start = midnight(date_from - timedelta(days=days))
        except OverflowError as e:
            # date.max/date.min в запросе: дата «день после to» уже не существует.
            raise InvalidFinancePeriod("Даты периода выходят за допустимый диапазон") from e
        prev_end = start
        return cls(
            tz=tz,
            date_from=date_from,
            date_to=date_to,
            start=start,
            end=end,
            granularity=granularity,
            prev_start=prev_start,
            prev_end=prev_end,
        )

    @property
    def days(self) -> int:
        return (self.date_to - self.date_from).days + 1

    @property
    def bucket_interval(self) -> str:
        """SQL-литерал шага бакета из белого списка (не пользовательский ввод)."""
        return _BUCKET_INTERVAL[self.granularity]
