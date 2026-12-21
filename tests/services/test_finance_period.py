"""FinancePeriod: границы произвольного периода в поясе админа и прошлый отрезок."""
from datetime import date, datetime, timedelta, timezone

import pytest

from services.finance.period import InvalidFinancePeriod, FinancePeriod


def test_boundaries_use_admin_timezone():
    period = FinancePeriod.build(date(2026, 10, 1), date(2026, 10, 31), "Europe/Moscow")

    # Москва — UTC+3: полночь 1 октября = 21:00 30 сентября UTC.
    assert period.start == datetime(2026, 9, 30, 21, 0, tzinfo=timezone.utc)
    assert period.end == datetime(2026, 10, 31, 21, 0, tzinfo=timezone.utc)
    assert period.days == 31


def test_end_is_midnight_after_to_exclusive():
    period = FinancePeriod.build(date(2026, 10, 5), date(2026, 10, 5), "UTC")

    assert period.end - period.start == timedelta(days=1)
    assert period.days == 1


def test_previous_segment_has_same_length_and_touches_start():
    period = FinancePeriod.build(date(2026, 10, 1), date(2026, 10, 31), "UTC")

    assert period.prev_end == period.start
    assert period.start - period.prev_start == timedelta(days=period.days)


def test_week_and_month_granularity_intervals():
    week = FinancePeriod.build(date(2026, 1, 1), date(2026, 3, 31), "UTC", "week")
    month = FinancePeriod.build(date(2026, 1, 1), date(2026, 12, 31), "UTC", "month")

    assert week.bucket_interval == "1 week"
    assert month.bucket_interval == "1 month"


def test_full_three_calendar_years_are_allowed():
    # 2024 високосный: три календарных года — это 1096 дней, а не 1095.
    period = FinancePeriod.build(date(2024, 1, 1), date(2026, 12, 31), "UTC", "month")

    assert period.days == 1096


@pytest.mark.parametrize("day", [date.min, date.max])
def test_dates_outside_supported_range_are_rejected(day):
    with pytest.raises(InvalidFinancePeriod):
        FinancePeriod.build(day, day, "UTC")


@pytest.mark.parametrize(
    "date_from,date_to,tz,granularity",
    [
        (date(2026, 10, 2), date(2026, 10, 1), "UTC", "day"),  # from позже to
        (date(2020, 1, 1), date(2026, 1, 1), "UTC", "month"),  # больше 3 лет
        (date(2025, 1, 1), date(2026, 12, 31), "UTC", "day"),  # ряд по дням > 366
        (date(2026, 10, 1), date(2026, 10, 2), "Nowhere/City", "day"),  # неизвестный пояс
        (date(2026, 10, 1), date(2026, 10, 2), "UTC", "year"),  # неверный шаг
    ],
)
def test_invalid_period(date_from, date_to, tz, granularity):
    with pytest.raises(InvalidFinancePeriod):
        FinancePeriod.build(date_from, date_to, tz, granularity)
