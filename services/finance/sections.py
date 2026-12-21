"""Секции финансового отчёта. Каждая отвечает за один блок ответа.

Новый блок = новая секция в ``default_finance_sections()``; сервис и эндпоинт
не меняются. Все секции работают на одном снимке БД (см. FinanceReportService).
"""

from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional, Protocol

import asyncpg

from services.admin_stats.sections import PAID_AT, TARIFF_FROM_PAYMENT_TYPE
from services.finance.period import FinancePeriod


class FinanceSection(Protocol):
    """Блок ответа: ``name`` — ключ в JSON, ``load`` — данные за период."""

    name: str

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> Any: ...


def _money(value: Any) -> Optional[float]:
    """NUMERIC из asyncpg → float с копейками; NULL остаётся None."""
    return None if value is None else round(float(value), 2)


def _window(period: FinancePeriod) -> tuple[datetime, datetime]:
    return period.start, period.end


# Возвраты, которые отчёт имеет право учитывать: успешные и только по платежам,
# которые лежат в payments как succeeded. Синхронизация уже фильтрует чужие
# платежи при записи, но чтение не должно полагаться на одну таблицу refunds.
_SUCCEEDED_REFUNDS = """
    SELECT r.payment_id, r.amount, r.created_at
    FROM refunds r
    WHERE r.status = 'succeeded'
      AND EXISTS (
          SELECT 1 FROM payments p
          WHERE p.payment_id = r.payment_id AND p.status = 'succeeded'
      )
"""


class Summary:
    """Деньги периода и такой же отрезок перед ним.

    ``refunds`` — возвраты по дате создания (``refunds.created_at``), а не по
    дате успешного завершения: возврат, созданный в сентябре, а завершённый в
    октябре, попадёт в сентябрь. Это не возвраты именно по платежам периода.
    ``fee``/``net_income`` — None, пока ни один платёж периода не синхронизирован
    с ЮKassa; ``financials_coverage`` показывает, по скольким платежам данные есть.
    """

    name = "summary"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> Dict[str, Any]:
        current = await self._window(conn, period.start, period.end)
        previous = await self._window(conn, period.prev_start, period.prev_end)
        return {**current, "previous": previous}

    @staticmethod
    async def _window(conn: asyncpg.Connection, start: datetime, end: datetime) -> Dict[str, Any]:
        row = await conn.fetchrow(
            f"""
            WITH paid AS (
                SELECT ROUND(p.amount::numeric, 2) AS amount, p.tg_id, pf.income_amount, pf.fee
                FROM payments p
                LEFT JOIN payment_financials pf ON pf.payment_id = p.payment_id
                WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
            )
            SELECT COALESCE(SUM(amount), 0) AS revenue,
                   COUNT(*) AS payments_count,
                   COUNT(DISTINCT tg_id) AS paying_users,
                   SUM(COALESCE(fee, amount - income_amount)) AS fee,
                   SUM(income_amount) AS income,
                   COUNT(*) FILTER (WHERE income_amount IS NOT NULL) AS synced
            FROM paid
            """,
            start,
            end,
        )
        refunds_row = await conn.fetchrow(
            f"""
            SELECT COALESCE(SUM(amount), 0) AS refunds
            FROM ({_SUCCEEDED_REFUNDS}) sr
            WHERE created_at >= $1 AND created_at < $2
            """,
            start,
            end,
        )
        revenue = row["revenue"] or Decimal(0)
        refunds = refunds_row["refunds"] or Decimal(0)
        count = row["payments_count"]
        synced = row["synced"]
        income = row["income"]
        return {
            "revenue": _money(revenue),
            "refunds": _money(refunds),
            "net_revenue": _money(revenue - refunds),
            # Комиссию и чистое зачисление не выдумываем: без синхронизации это None.
            "fee": _money(row["fee"]) if synced else None,
            "net_income": _money(income - refunds) if synced else None,
            "payments_count": count,
            "paying_users": row["paying_users"],
            "avg_check": round(float(revenue) / count, 2) if count else 0.0,
            "financials_coverage": {"synced": synced, "total": count},
        }


class Series:
    """Ряд по бакетам ``day|week|month``; пустые бакеты присутствуют с нулями.

    ``fee``/``net_income`` бакета считаются только по синхронизированным
    платежам, поэтому рядом лежит ``financials_coverage``: без него неполные
    данные выглядели бы как полные. Возврат в бакете без продаж даёт
    отрицательный ``net_income`` (``-refunds``), поэтому при полной синхронизации
    сумма ряда сходится с ``summary.net_income``.
    """

    name = "series"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> List[Dict[str, Any]]:
        rows = await conn.fetch(
            f"""
            WITH bounds AS (
                SELECT date_trunc($3, $1::timestamptz AT TIME ZONE $4::text) AS first_bucket,
                       date_trunc($3, ($2::timestamptz - interval '1 microsecond') AT TIME ZONE $4::text) AS last_bucket
            ),
            buckets AS (
                SELECT generate_series(first_bucket, last_bucket, '{period.bucket_interval}') AS bucket
                FROM bounds
            ),
            paid AS (
                SELECT date_trunc($3, {PAID_AT} AT TIME ZONE $4::text) AS bucket,
                       ROUND(p.amount::numeric, 2) AS amount, pf.income_amount, pf.fee
                FROM payments p
                LEFT JOIN payment_financials pf ON pf.payment_id = p.payment_id
                WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
            ),
            paid_agg AS (
                SELECT bucket, COUNT(*) AS payments_count, SUM(amount) AS revenue,
                       SUM(COALESCE(fee, amount - income_amount)) AS fee,
                       SUM(income_amount) AS income,
                       COUNT(*) FILTER (WHERE income_amount IS NOT NULL) AS synced
                FROM paid GROUP BY bucket
            ),
            refund_agg AS (
                SELECT date_trunc($3, created_at AT TIME ZONE $4::text) AS bucket, SUM(amount) AS refunds
                FROM ({_SUCCEEDED_REFUNDS}) sr
                WHERE created_at >= $1 AND created_at < $2
                GROUP BY 1
            )
            SELECT to_char(b.bucket, 'YYYY-MM-DD') AS bucket,
                   COALESCE(pa.revenue, 0) AS revenue,
                   COALESCE(pa.payments_count, 0) AS payments_count,
                   COALESCE(pa.synced, 0) AS synced,
                   COALESCE(ra.refunds, 0) AS refunds,
                   pa.fee AS fee,
                   -- Возврат в бакете без продаж — отрицательный net_income, иначе
                   -- сумма ряда не сойдётся со summary.net_income. Пустой бакет — NULL,
                   -- а платежи без финансовых данных — NULL (данных о зачислении нет).
                   CASE
                       WHEN pa.payments_count IS NULL THEN
                           CASE WHEN ra.refunds IS NULL THEN NULL ELSE -ra.refunds END
                       WHEN pa.income IS NULL THEN NULL
                       ELSE pa.income - COALESCE(ra.refunds, 0)
                   END AS net_income
            FROM buckets b
            LEFT JOIN paid_agg pa ON pa.bucket = b.bucket
            LEFT JOIN refund_agg ra ON ra.bucket = b.bucket
            ORDER BY b.bucket
            """,
            period.start,
            period.end,
            period.granularity,
            period.tz,
        )
        return [
            {
                "bucket": r["bucket"],
                "revenue": _money(r["revenue"]),
                "payments_count": r["payments_count"],
                "refunds": _money(r["refunds"]),
                "fee": _money(r["fee"]),
                "net_income": _money(r["net_income"]),
                "financials_coverage": {"synced": r["synced"], "total": r["payments_count"]},
            }
            for r in rows
        ]


class ByOperation:
    """Покупки ключей и продления: число оплат, выручка, возвраты, комиссия.

    Возвраты берутся по дате создания (``refunds.created_at``) и только по
    платежам периода. Возврат периода по более раннему платежу в разбивку не
    попадает — он виден в ``summary.refunds``; поэтому сумма ``refunds`` по
    операциям может быть меньше сводной.

    ``fee``/``net_income`` считаются по синхронизированным платежам, а
    ``financials_coverage`` показывает, по скольким из них данные уже есть.
    """

    name = "operations"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> List[Dict[str, Any]]:
        rows = await conn.fetch(
            f"""
            SELECT SPLIT_PART(p.payment_type, '|', 1) AS operation,
                   COUNT(*) AS count,
                   COUNT(*) FILTER (WHERE pf.income_amount IS NOT NULL) AS synced,
                   SUM(ROUND(p.amount::numeric, 2)) AS revenue,
                   COALESCE(SUM(rf.refunds), 0) AS refunds,
                   SUM(COALESCE(pf.fee, ROUND(p.amount::numeric, 2) - pf.income_amount)) AS fee,
                   SUM(pf.income_amount) - COALESCE(SUM(rf.refunds), 0) AS net_income
            FROM payments p
            LEFT JOIN payment_financials pf ON pf.payment_id = p.payment_id
            LEFT JOIN (
                SELECT r.payment_id, SUM(r.amount) AS refunds
                FROM ({_SUCCEEDED_REFUNDS}) r
                WHERE r.created_at >= $1 AND r.created_at < $2
                GROUP BY r.payment_id
            ) rf ON rf.payment_id = p.payment_id
            WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
            GROUP BY 1
            ORDER BY revenue DESC, operation
            """,
            *_window(period),
        )
        return [
            {
                "operation": r["operation"],
                "count": r["count"],
                "revenue": _money(r["revenue"]),
                "refunds": _money(r["refunds"]),
                "fee": _money(r["fee"]),
                "net_income": _money(r["net_income"]),
                "financials_coverage": {"synced": r["synced"], "total": r["count"]},
            }
            for r in rows
        ]


class ByTariff:
    """Оплаты по тарифам: покупка — тариф из payment_type, продление — тариф ключа."""

    name = "tariffs"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> List[Dict[str, Any]]:
        rows = await conn.fetch(
            f"""
            WITH paid AS (
                SELECT ROUND(p.amount::numeric, 2) AS amount,
                       {TARIFF_FROM_PAYMENT_TYPE} AS tariff_id
                FROM payments p
                WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
            )
            SELECT paid.tariff_id, COALESCE(t.name_tariff, 'Тариф не найден') AS tariff,
                   COUNT(*) AS count, SUM(paid.amount) AS revenue
            FROM paid LEFT JOIN tariff t ON t.id = paid.tariff_id
            GROUP BY paid.tariff_id, t.name_tariff
            ORDER BY count DESC, revenue DESC, tariff
            """,
            *_window(period),
        )
        return [
            {
                "tariff_id": r["tariff_id"],
                "tariff": r["tariff"],
                "count": r["count"],
                "revenue": _money(r["revenue"]),
            }
            for r in rows
        ]


class ByPaymentMethod:
    """Способ оплаты из payment_financials; без синхронизации — группа unknown."""

    name = "payment_methods"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> List[Dict[str, Any]]:
        rows = await conn.fetch(
            f"""
            SELECT COALESCE(pf.payment_method, 'unknown') AS method,
                   COUNT(*) AS count, SUM(ROUND(p.amount::numeric, 2)) AS revenue
            FROM payments p
            LEFT JOIN payment_financials pf ON pf.payment_id = p.payment_id
            WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
            GROUP BY 1
            ORDER BY revenue DESC, method
            """,
            *_window(period),
        )
        return [
            {"method": r["method"], "count": r["count"], "revenue": _money(r["revenue"])}
            for r in rows
        ]


class ByPromo:
    """Оплаты с промокодом: сколько заплатили и сколько скидка отняла."""

    name = "promos"

    async def load(self, conn: asyncpg.Connection, period: FinancePeriod) -> List[Dict[str, Any]]:
        rows = await conn.fetch(
            f"""
            SELECT p.promo_code_id, COALESCE(pc.code, 'Код удалён') AS code,
                   COUNT(*) AS count,
                   SUM(ROUND(p.amount::numeric, 2)) AS revenue,
                   SUM(ROUND(p.promo_discount::numeric, 2)) AS discount
            FROM payments p
            LEFT JOIN promo_codes pc ON pc.id = p.promo_code_id
            WHERE p.status = 'succeeded' AND {PAID_AT} >= $1 AND {PAID_AT} < $2
              AND p.promo_code_id IS NOT NULL
            GROUP BY p.promo_code_id, pc.code
            ORDER BY count DESC, revenue DESC, code
            """,
            *_window(period),
        )
        return [
            {
                "promo_code_id": r["promo_code_id"],
                "code": r["code"],
                "count": r["count"],
                "revenue": _money(r["revenue"]),
                "discount": _money(r["discount"]),
            }
            for r in rows
        ]
