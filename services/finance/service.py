"""Сборка ответа финансового отчёта из независимых секций."""

from typing import Any, Dict, Sequence

import asyncpg

from logger import logger
from services.finance.period import FinancePeriod
from services.finance.sections import (
    ByOperation,
    ByPaymentMethod,
    ByPromo,
    ByTariff,
    FinanceSection,
    Series,
    Summary,
)


def default_finance_sections() -> list[FinanceSection]:
    return [Summary(), Series(), ByOperation(), ByTariff(), ByPaymentMethod(), ByPromo()]


class FinanceReportService:
    """Считает все секции на одном соединении в одной read-only транзакции.

    REPEATABLE READ: сводка, ряд и разбивки видят один снимок БД и сходятся между собой.
    """

    def __init__(self, pool: asyncpg.Pool, sections: Sequence[FinanceSection] | None = None):
        self.pool = pool
        self.sections = list(sections) if sections is not None else default_finance_sections()

    async def get(self, period: FinancePeriod) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "from": period.date_from,
            "to": period.date_to,
            "tz": period.tz,
            "granularity": period.granularity,
            "days": period.days,
            "currency": "RUB",
        }
        try:
            async with self.pool.acquire() as conn:
                async with conn.transaction(isolation="repeatable_read", readonly=True):
                    for section in self.sections:
                        result[section.name] = await section.load(conn, period)
        except Exception as e:
            logger.error("finance: ошибка запросов", error=str(e))
            raise
        return result
