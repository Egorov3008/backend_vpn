"""Ответ финансового отчёта (GET /admin/finance)."""

from datetime import date
from typing import List, Literal, Optional

from pydantic import BaseModel, Field


class FinanceCoverage(BaseModel):
    """Сколько успешных платежей периода уже имеют финансовые данные ЮKassa."""

    synced: int
    total: int


class FinanceSummaryWindow(BaseModel):
    revenue: float
    refunds: float
    net_revenue: float
    # None, пока ни один платёж окна не синхронизирован с ЮKassa.
    fee: Optional[float] = None
    net_income: Optional[float] = None
    payments_count: int
    paying_users: int
    avg_check: float
    financials_coverage: FinanceCoverage


class FinanceSummary(FinanceSummaryWindow):
    # Такой же по длине отрезок непосредственно перед началом периода.
    previous: FinanceSummaryWindow


class FinanceSeriesPoint(BaseModel):
    # Дата начала бакета: день, понедельник недели или первое число месяца.
    bucket: str
    revenue: float
    payments_count: int
    refunds: float
    # Комиссия и чистое зачисление — только по синхронизированным платежам бакета;
    # coverage показывает, по скольким из них данные уже есть.
    fee: Optional[float] = None
    net_income: Optional[float] = None
    financials_coverage: FinanceCoverage


class FinanceOperation(BaseModel):
    operation: str
    count: int
    revenue: float
    refunds: float
    fee: Optional[float] = None
    net_income: Optional[float] = None
    financials_coverage: FinanceCoverage


class FinanceTariff(BaseModel):
    tariff_id: Optional[int] = None
    tariff: str
    count: int
    revenue: float


class FinancePaymentMethod(BaseModel):
    # bank_card, sbp, ... или unknown, если платёж ещё не синхронизирован.
    method: str
    count: int
    revenue: float


class FinancePromo(BaseModel):
    promo_code_id: int
    code: str
    count: int
    revenue: float
    discount: float


class AdminFinanceResponse(BaseModel):
    # ``from`` — зарезервированное слово Python, поэтому alias; FastAPI сериализует по алиасу.
    date_from: date = Field(..., alias="from")
    date_to: date = Field(..., alias="to")
    tz: str
    granularity: Literal["day", "week", "month"]
    days: int
    currency: str
    summary: FinanceSummary
    series: List[FinanceSeriesPoint]
    operations: List[FinanceOperation]
    tariffs: List[FinanceTariff]
    payment_methods: List[FinancePaymentMethod]
    promos: List[FinancePromo]
