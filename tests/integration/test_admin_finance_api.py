"""GET /api/v1/admin/finance на живой БД: сводка, ряд по бакетам и разбивки.

Период фиксирован (октябрь 2026, уже прошёл), поэтому результат не зависит
от текущей даты. Финансовые поля (комиссия, зачисление, возвраты) лежат в
payment_financials/refunds — их наполняет синхронизация с ЮKassa, в тестах
пишем прямым SQL.
"""
import uuid
from datetime import datetime, timezone

import pytest

from tests.integration.conftest import FAMILY_TARIFF_ID, STANDARD_TARIFF_ID
from tests.integration.helpers import insert_key

URL = "/api/v1/admin/finance"
UTC = timezone.utc
START = datetime(2026, 10, 1, tzinfo=UTC)
END = datetime(2026, 11, 1, tzinfo=UTC)


def _at(day: int, hour: int = 12) -> datetime:
    return datetime(2026, 10, day, hour, tzinfo=UTC)


async def add_payment(
    backend,
    tg_id: int,
    amount: float,
    paid_at: datetime,
    *,
    payment_type: str | None = None,
    status: str = "succeeded",
) -> str:
    payment_id = f"fin-{uuid.uuid4().hex[:10]}"
    await backend.pool.execute(
        "INSERT INTO payments (payment_id, tg_id, amount, status, payment_type, created_at, succeeded_at)"
        " VALUES ($1, $2, $3, $4, $5, $6, $7)",
        payment_id,
        tg_id,
        amount,
        status,
        payment_type or f"create_key|{STANDARD_TARIFF_ID}",
        paid_at,
        paid_at if status == "succeeded" else None,
    )
    return payment_id


async def add_financials(backend, payment_id: str, amount: float, income: float, method: str = "bank_card") -> None:
    await backend.pool.execute(
        "INSERT INTO payment_financials"
        " (payment_id, income_amount, fee, refunded_amount, payment_method, captured_at)"
        " VALUES ($1, $2, $3, 0, $4, NOW())",
        payment_id,
        income,
        round(amount - income, 2),
        method,
    )


async def add_refund(
    backend, payment_id: str, amount: float, created_at: datetime, *, status: str = "succeeded"
) -> None:
    await backend.pool.execute(
        "INSERT INTO refunds (id, payment_id, status, amount, created_at) VALUES ($1, $2, $3, $4, $5)",
        f"ref-{uuid.uuid4().hex[:10]}",
        payment_id,
        status,
        amount,
        created_at,
    )


async def get_finance(backend, **params) -> dict:
    query = {"from": "2026-10-01", "to": "2026-10-31", "tz": "UTC", "granularity": "day", **params}
    resp = await backend.client.get(URL, params=query)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_summary_refunds_commission_and_breakdowns(backend):
    family_key = await insert_key(backend, 2, tariff_id=FAMILY_TARIFF_ID, expiry_time=0, in_panel=False)
    buy = await add_payment(backend, 1, 199, _at(5))
    renew = await add_payment(backend, 2, 349, _at(5, 13), payment_type=f"renew_key|{family_key}")
    await add_financials(backend, buy, 199, 190, "bank_card")
    await add_financials(backend, renew, 349, 334, "sbp")
    await add_refund(backend, buy, 50, _at(10))

    promo_id = await backend.pool.fetchval(
        "INSERT INTO promo_codes (code, discount_percent, starts_at, ends_at) VALUES ($1, 10, $2, $3) RETURNING id",
        "TEST10",
        datetime(2026, 1, 1, tzinfo=UTC),
        datetime(2027, 1, 1, tzinfo=UTC),
    )
    await backend.pool.execute(
        "UPDATE payments SET promo_code_id = $2, promo_discount = 39 WHERE payment_id = $1", renew, promo_id
    )

    body = await get_finance(backend)

    assert (body["from"], body["to"]) == ("2026-10-01", "2026-10-31")
    assert body["days"] == 31 and body["currency"] == "RUB"

    summary = body["summary"]
    assert summary["revenue"] == pytest.approx(548)
    assert summary["refunds"] == pytest.approx(50)
    assert summary["net_revenue"] == pytest.approx(498)
    assert summary["fee"] == pytest.approx(24)
    assert summary["net_income"] == pytest.approx(474)
    assert summary["payments_count"] == 2
    assert summary["paying_users"] == 2
    assert summary["avg_check"] == pytest.approx(274)
    assert summary["financials_coverage"] == {"synced": 2, "total": 2}
    assert summary["previous"]["revenue"] == 0

    operations = {op["operation"]: op for op in body["operations"]}
    assert operations["create_key"]["revenue"] == pytest.approx(199)
    assert operations["create_key"]["refunds"] == pytest.approx(50)
    assert operations["create_key"]["fee"] == pytest.approx(9)
    assert operations["create_key"]["net_income"] == pytest.approx(140)
    assert operations["renew_key"]["revenue"] == pytest.approx(349)

    assert {t["tariff"]: (t["count"], t["revenue"]) for t in body["tariffs"]} == {
        "Стандарт": (1, 199),
        "Семейный": (1, 349),
    }
    assert {m["method"]: (m["count"], m["revenue"]) for m in body["payment_methods"]} == {
        "bank_card": (1, 199),
        "sbp": (1, 349),
    }
    assert body["promos"] == [
        {"promo_code_id": promo_id, "code": "TEST10", "count": 1, "revenue": 349, "discount": 39}
    ]

    series = body["series"]
    assert len(series) == 31
    assert sum(point["revenue"] for point in series) == pytest.approx(548)
    assert series[4]["revenue"] == pytest.approx(548)
    assert series[4]["fee"] == pytest.approx(24)
    assert series[9]["refunds"] == pytest.approx(50)
    # Возврат в день без продаж уменьшает net_income этого дня, поэтому ряд
    # сходится со сводкой, а не теряет возврат.
    assert series[9]["net_income"] == pytest.approx(-50)
    assert sum(point["net_income"] for point in series if point["net_income"] is not None) == pytest.approx(
        summary["net_income"]
    )
    assert series[0]["revenue"] == 0 and series[0]["fee"] is None and series[0]["net_income"] is None


async def test_day_boundaries_follow_admin_timezone(backend):
    # 21:30 UTC 30 сентября — уже 00:30 1 октября по Москве (UTC+3).
    await add_payment(backend, 1, 199, datetime(2026, 9, 30, 21, 30, tzinfo=UTC))

    utc = await get_finance(backend, **{"from": "2026-10-01", "to": "2026-10-01"})
    msk = await get_finance(backend, **{"from": "2026-10-01", "to": "2026-10-01", "tz": "Europe/Moscow"})

    assert utc["summary"]["revenue"] == 0
    assert msk["summary"]["revenue"] == pytest.approx(199)
    assert msk["series"][0]["bucket"] == "2026-10-01"
    assert msk["series"][0]["revenue"] == pytest.approx(199)


async def test_empty_period_has_zeroes_and_no_financials(backend):
    body = await get_finance(backend, **{"from": "2026-10-01", "to": "2026-10-07"})

    assert body["summary"] == {
        "revenue": 0,
        "refunds": 0,
        "net_revenue": 0,
        "fee": None,
        "net_income": None,
        "payments_count": 0,
        "paying_users": 0,
        "avg_check": 0,
        "financials_coverage": {"synced": 0, "total": 0},
        "previous": {
            "revenue": 0,
            "refunds": 0,
            "net_revenue": 0,
            "fee": None,
            "net_income": None,
            "payments_count": 0,
            "paying_users": 0,
            "avg_check": 0,
            "financials_coverage": {"synced": 0, "total": 0},
        },
    }
    assert len(body["series"]) == 7
    assert all(point["revenue"] == 0 and point["fee"] is None for point in body["series"])
    assert body["operations"] == body["tariffs"] == body["payment_methods"] == body["promos"] == []


async def test_unsynced_payments_lower_coverage_and_keep_commission_null(backend):
    synced = await add_payment(backend, 1, 199, _at(5))
    unsynced = await add_payment(backend, 2, 349, _at(6))  # финансовых данных ещё нет
    await add_financials(backend, synced, 199, 190)
    await add_refund(backend, unsynced, 50, _at(6))

    summary = (await get_finance(backend))["summary"]

    assert summary["financials_coverage"] == {"synced": 1, "total": 2}
    # Комиссия известна только по одному платежу; None здесь означал бы «данных нет вовсе».
    assert summary["fee"] == pytest.approx(9)
    # Сводка вычитает все возвраты периода: 190 зачисления минус 50.
    assert summary["net_income"] == pytest.approx(140)
    body = await get_finance(backend)
    methods = {m["method"]: m["count"] for m in body["payment_methods"]}
    assert methods == {"bank_card": 1, "unknown": 1}
    # Неполнота данных видна и в разбивках, а не только в сводке.
    assert body["operations"][0]["financials_coverage"] == {"synced": 1, "total": 2}
    days = {point["bucket"]: point for point in body["series"]}
    assert days["2026-10-05"]["financials_coverage"] == {"synced": 1, "total": 1}
    assert days["2026-10-05"]["fee"] == pytest.approx(9)
    # Возврат в бакете с несинхронизированным платежом: net_income неизвестен
    # (None), но сам возврат виден отдельным полем — контракт зафиксирован.
    assert days["2026-10-06"]["financials_coverage"] == {"synced": 0, "total": 1}
    assert days["2026-10-06"]["fee"] is None
    assert days["2026-10-06"]["refunds"] == pytest.approx(50)
    assert days["2026-10-06"]["net_income"] is None


async def test_several_refunds_do_not_double_revenue(backend):
    payment = await add_payment(backend, 1, 199, _at(5))
    await add_financials(backend, payment, 199, 190)
    await add_refund(backend, payment, 30, _at(7))
    await add_refund(backend, payment, 20, _at(8))
    await add_refund(backend, payment, 999, _at(8), status="canceled")  # отменённый не учитываем

    body = await get_finance(backend)

    assert body["summary"]["revenue"] == pytest.approx(199)
    assert body["summary"]["refunds"] == pytest.approx(50)
    assert body["operations"][0]["revenue"] == pytest.approx(199)
    assert body["operations"][0]["refunds"] == pytest.approx(50)
    assert body["operations"][0]["net_income"] == pytest.approx(140)


async def test_refunds_of_non_local_or_failed_payments_are_ignored(backend):
    """Отчёт не доверяет одной таблице refunds: платёж должен быть локально succeeded."""
    await add_refund(backend, "foreign-payment", 50, _at(3))
    pending = await add_payment(backend, 1, 199, _at(5), status="pending")
    await add_refund(backend, pending, 25, _at(6))

    body = await get_finance(backend)

    assert body["summary"]["refunds"] == 0
    assert body["series"][2]["refunds"] == 0 and body["series"][5]["refunds"] == 0
    assert body["operations"] == []


async def test_refunds_are_counted_by_refund_date_not_payment_date(backend):
    payment = await add_payment(backend, 1, 199, datetime(2026, 9, 20, tzinfo=UTC))
    await add_refund(backend, payment, 50, _at(3))

    october = await get_finance(backend)

    assert october["summary"]["revenue"] == 0  # платёж был в сентябре
    assert october["summary"]["refunds"] == pytest.approx(50)  # а возврат — в октябре


@pytest.mark.parametrize(
    "params",
    [
        {"from": "2026-10-02", "to": "2026-10-01"},
        {"from": "2020-01-01", "to": "2026-01-01", "granularity": "month"},
        {"from": "2025-01-01", "to": "2026-12-31", "granularity": "day"},
        {"from": "2026-10-01", "to": "2026-10-02", "tz": "Nowhere/City"},
        {"granularity": "year"},
        {"from": "2026-10-01"},
    ],
)
async def test_rejects_bad_period(backend, params):
    resp = await backend.client.get(URL, params=params)
    assert resp.status_code == 422


async def test_requires_admin_or_bot_auth(backend):
    resp = await backend.client.get(
        URL, params={"from": "2026-10-01", "to": "2026-10-31"}, headers={"X-Bot-Secret": "wrong"}
    )
    assert resp.status_code in (401, 403)


async def test_week_and_month_granularity_buckets(backend):
    await add_payment(backend, 1, 199, datetime(2026, 10, 5, tzinfo=UTC))

    week = await get_finance(backend, granularity="week")
    month = await get_finance(backend, granularity="month")

    assert week["series"][0]["bucket"] == "2026-09-28"  # понедельник недели с 1 октября
    assert month["series"] == [
        {
            "bucket": "2026-10-01",
            "revenue": 199,
            "payments_count": 1,
            "refunds": 0,
            "fee": None,
            "net_income": None,
            "financials_coverage": {"synced": 0, "total": 1},
        }
    ]


async def test_refund_of_previous_period_payment_is_not_attributed_to_operations(backend):
    """Возврат в октябре по сентябрьскому платежу: в сводке есть, в разбивке — нет."""
    payment = await add_payment(backend, 1, 199, datetime(2026, 9, 20, tzinfo=UTC))
    await add_financials(backend, payment, 199, 190)
    await add_refund(backend, payment, 50, _at(3))

    body = await get_finance(backend)

    assert body["summary"]["refunds"] == pytest.approx(50)
    assert body["operations"] == []


async def test_refund_after_period_is_not_attributed_to_october_operations(backend):
    """Возврат в ноябре по октябрьскому платежу не уменьшает октябрьские разбивки."""
    payment = await add_payment(backend, 1, 199, _at(5))
    await add_financials(backend, payment, 199, 190)
    await add_refund(backend, payment, 50, datetime(2026, 11, 5, tzinfo=UTC))

    body = await get_finance(backend)

    assert body["summary"]["refunds"] == 0
    assert body["operations"][0]["revenue"] == pytest.approx(199)
    assert body["operations"][0]["refunds"] == 0
    assert body["operations"][0]["net_income"] == pytest.approx(190)


async def test_previous_window_has_its_own_financials_and_refunds(backend):
    """Предыдущий отрезок (31 день перед 1 октября) сравнивается на равных с текущим."""
    september = await add_payment(backend, 1, 199, datetime(2026, 9, 20, tzinfo=UTC))
    await add_financials(backend, september, 199, 190)
    await add_refund(backend, september, 50, datetime(2026, 9, 25, tzinfo=UTC))

    summary = (await get_finance(backend))["summary"]

    assert summary["revenue"] == 0 and summary["fee"] is None
    assert summary["previous"] == {
        "revenue": 199,
        "refunds": 50,
        "net_revenue": 149,
        "fee": 9,
        "net_income": 140,
        "payments_count": 1,
        "paying_users": 1,
        "avg_check": 199,
        "financials_coverage": {"synced": 1, "total": 1},
    }


@pytest.mark.parametrize("granularity", ["week", "month"])
async def test_week_and_month_series_reconcile_with_summary(backend, granularity):
    buy = await add_payment(backend, 1, 199, _at(5))
    renew = await add_payment(backend, 2, 349, _at(19), payment_type="renew_key|k@example.com")
    await add_financials(backend, buy, 199, 190)
    await add_financials(backend, renew, 349, 334)
    await add_refund(backend, buy, 50, _at(25))

    body = await get_finance(backend, granularity=granularity)
    summary, series = body["summary"], body["series"]

    assert sum(point["revenue"] for point in series) == pytest.approx(summary["revenue"])
    assert sum(point["refunds"] for point in series) == pytest.approx(summary["refunds"])
    assert sum(point["payments_count"] for point in series) == summary["payments_count"]
    assert sum(point["net_income"] for point in series if point["net_income"] is not None) == pytest.approx(
        summary["net_income"]
    )
    assert {
        "synced": sum(point["financials_coverage"]["synced"] for point in series),
        "total": sum(point["financials_coverage"]["total"] for point in series),
    } == summary["financials_coverage"]


async def test_renewal_of_a_deleted_key_falls_back_to_unknown_tariff(backend):
    """Продление по платежу, чей ключ уже удалён: тариф не находится, но деньги учитываются."""
    deleted_email = "deleted-key@example.com"
    await add_payment(backend, 1, 199, _at(5), payment_type=f"renew_key|{deleted_email}")

    body = await get_finance(backend)

    assert body["tariffs"] == [
        {"tariff_id": None, "tariff": "Тариф не найден", "count": 1, "revenue": 199}
    ]
