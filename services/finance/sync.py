"""Синхронизация финансовых полей ЮKassa в payment_financials и refunds.

Отчёт (services/finance/sections.py) считает выручку по локальной ``payments``,
а комиссию, чистое зачисление и возвраты — по этим таблицам. Их наполняет:

* ежедневная фоновая джоба ``finance_sync`` (background/scheduler.py) — окно
  ``now - FINANCE_SYNC_LOOKBACK_DAYS .. now``, чтобы догнать запоздавшие вебхуки;
* разовый скрипт ``scripts/backfill_finance.py`` — история после деплоя.

Запись идемпотентна (upsert по первичному ключу), поэтому повторный проход по
тому же окну безопасен. Если креды ЮKassa не заданы — синхронизация пропускается.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Dict, List, Optional, Protocol

import asyncpg

from config import settings
from logger import logger

# GET /v3/payments и /v3/refunds отдают максимум 100 записей на страницу.
PAGE_LIMIT = 100
# Предохранитель от бесконечного обхода: 200 страниц = 20 000 записей на окно.
MAX_PAGES = 200
# Сколько «открытых» возвратов за один проход перечитывать по одному:
# pending → succeeded может случиться уже после того, как возврат выпал из окна.
OPEN_REFUNDS_LIMIT = 500
# После стольких неудачных перезапросов подряд считаем ЮKassa недоступной и
# прекращаем проход, чтобы серия таймаутов не занимала джобу на часы.
MAX_CONSECUTIVE_ERRORS = 3
REQUEST_TIMEOUT_SECONDS = 30
MAX_ATTEMPTS = 4
BASE_RETRY_DELAY_SECONDS = 2.0

MONEY_QUANTUM = Decimal("0.01")


class FinanceSourceError(RuntimeError):
    """ЮKassa недоступна или вернула ошибку, которую не удалось обработать."""


@dataclass
class Page:
    """Одна страница списка: записи в виде плоских словарей и курсор следующей."""

    items: List[Dict[str, Any]] = field(default_factory=list)
    next_cursor: Optional[str] = None


class FinanceSource(Protocol):
    async def list_payments(self, start: datetime, end: datetime, cursor: Optional[str]) -> Page: ...

    async def list_refunds(self, start: datetime, end: datetime, cursor: Optional[str]) -> Page: ...

    async def get_refund(self, refund_id: str) -> Optional[Dict[str, Any]]: ...


def _iso(value: datetime) -> str:
    """ISO 8601 в UTC — формат фильтров ЮKassa."""
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _amount_value(amount: Any) -> Optional[Decimal]:
    """Amount из SDK (``.value`` — Decimal) или число → Decimal без потери копеек."""
    if amount is None:
        return None
    value = getattr(amount, "value", amount)
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise FinanceSourceError(f"ЮKassa: неожиданный формат суммы {value!r}") from e


def _as_datetime(value: Any) -> Optional[datetime]:
    """SDK отдаёт даты из JSON строкой ISO 8601 — asyncpg ждёт datetime."""
    if value is None or isinstance(value, datetime):
        return value
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    raise FinanceSourceError(f"ЮKassa: неожиданный формат даты {value!r}")


class YooKassaFinanceSource:
    """Тонкая обёртка над SDK: списки платежей и возвратов с повтором на 429."""

    def __init__(
        self,
        shop_id: Optional[str] = None,
        secret_key: Optional[str] = None,
        timeout: float = REQUEST_TIMEOUT_SECONDS,
    ):
        self._shop_id = settings.yookassa_shop_id if shop_id is None else shop_id
        self._secret_key = settings.yookassa_secret_key if secret_key is None else secret_key
        self._timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self._shop_id and self._secret_key)

    def _prepare(self) -> None:
        import yookassa

        yookassa.Configuration.account_id = self._shop_id
        yookassa.Configuration.secret_key = self._secret_key

    async def list_payments(self, start: datetime, end: datetime, cursor: Optional[str]) -> Page:
        import yookassa

        params: Dict[str, Any] = {
            "captured_at.gte": _iso(start),
            "captured_at.lt": _iso(end),
            "limit": PAGE_LIMIT,
        }
        if cursor:
            params["cursor"] = cursor
        response = await self._request(lambda: yookassa.Payment.list(params))
        return Page(items=[self._payment(item) for item in response.items or []], next_cursor=response.next_cursor)

    async def list_refunds(self, start: datetime, end: datetime, cursor: Optional[str]) -> Page:
        import yookassa

        params: Dict[str, Any] = {
            "created_at.gte": _iso(start),
            "created_at.lt": _iso(end),
            "limit": PAGE_LIMIT,
        }
        if cursor:
            params["cursor"] = cursor
        response = await self._request(lambda: yookassa.Refund.list(params))
        return Page(items=[self._refund(item) for item in response.items or []], next_cursor=response.next_cursor)

    async def get_refund(self, refund_id: str) -> Optional[Dict[str, Any]]:
        """Один возврат по id; None — ЮKassa такого возврата не знает."""
        import yookassa
        from yookassa.domain.exceptions import NotFoundError

        try:
            item = await self._request(lambda: yookassa.Refund.find_one(refund_id))
        except FinanceSourceError as e:
            if isinstance(e.__cause__, NotFoundError):
                return None
            raise
        return None if item is None else self._refund(item)

    async def _request(self, call: Callable[[], Any]) -> Any:
        from yookassa.domain.exceptions import ApiError, TooManyRequestsError

        self._prepare()
        delay = BASE_RETRY_DELAY_SECONDS
        for attempt in range(1, MAX_ATTEMPTS + 1):
            wait = delay
            try:
                return await asyncio.wait_for(asyncio.to_thread(call), timeout=self._timeout)
            except TooManyRequestsError as e:
                if attempt == MAX_ATTEMPTS:
                    raise FinanceSourceError("ЮKassa: превышен лимит запросов") from e
                retry_after = self._retry_after(e)
                wait = retry_after if retry_after is not None else delay
                logger.warning("finance: 429 от ЮKassa, повтор", attempt=attempt, wait=wait)
            except ApiError as e:
                # 202 — результат ещё неизвестен, 5xx — временная неполадка ЮKassa;
                # остальные ошибки API (400/401/403/404/410) повтором не лечатся.
                if not self._is_transient_api_error(e):
                    raise FinanceSourceError(f"ЮKassa: ошибка API ({e})") from e
                if attempt == MAX_ATTEMPTS:
                    raise FinanceSourceError(f"ЮKassa: временная ошибка API ({e})") from e
                logger.warning(
                    "finance: временная ошибка ЮKassa, повтор", attempt=attempt, wait=wait, error=str(e)
                )
            except (asyncio.TimeoutError, OSError, AttributeError) as e:
                # OSError покрывает сетевые исключения requests (RequestException — IOError).
                # AttributeError — особенность SDK 3.10.1: client.py ловит любое исключение
                # запроса и читает e.response.status_code, а у сетевой ошибки response
                # равен None, поэтому исходное исключение теряется. Такие сбои тоже
                # временные, иначе один обрыв соединения отменял бы весь проход.
                if attempt == MAX_ATTEMPTS:
                    raise FinanceSourceError(f"ЮKassa недоступна: {e}") from e
                logger.warning(
                    "finance: сбой сети при запросе к ЮKassa, повтор", attempt=attempt, wait=wait, error=str(e)
                )
            except Exception as e:  # разбор ответа и прочие неожиданные ошибки
                raise FinanceSourceError(f"ЮKassa недоступна: {e}") from e
            if attempt < MAX_ATTEMPTS:
                await asyncio.sleep(wait)
                delay = min(delay * 2, 60)
        raise FinanceSourceError("ЮKassa: исчерпаны попытки")  # pragma: no cover

    @staticmethod
    def _is_transient_api_error(error: Exception) -> bool:
        code = getattr(error, "HTTP_CODE", 0)
        return code == 202 or code >= 500

    @staticmethod
    def _retry_after(error: Exception) -> Optional[float]:
        """Пауза из тела ошибки, если она там есть.

        SDK не отдаёт HTTP-заголовок ``Retry-After``, поэтому у настоящих
        ответов ЮKassa тела с ``retry_after`` обычно нет и работает
        экспоненциальная пауза; поле приходит от заглушки/тестов.
        """
        content = getattr(error, "content", None)
        if isinstance(content, dict):
            try:
                return float(content["retry_after"])
            except (KeyError, TypeError, ValueError):
                return None
        return None

    @staticmethod
    def _payment(item: Any) -> Dict[str, Any]:
        amount = _amount_value(item.amount)
        income = _amount_value(item.income_amount)
        refunded = _amount_value(item.refunded_amount)
        method = getattr(item.payment_method, "type", None) if item.payment_method else None
        return {
            "id": item.id,
            "amount": amount,
            "income_amount": income,
            "fee": None if amount is None or income is None else (amount - income).quantize(MONEY_QUANTUM),
            "refunded_amount": refunded if refunded is not None else Decimal("0.00"),
            "payment_method": method,
            "captured_at": _as_datetime(item.captured_at),
        }

    @staticmethod
    def _refund(item: Any) -> Dict[str, Any]:
        details = getattr(item, "cancellation_details", None)
        return {
            "id": item.id,
            "payment_id": item.payment_id,
            "status": item.status,
            "amount": _amount_value(item.amount),
            "created_at": _as_datetime(item.created_at),
            "cancellation_reason": getattr(details, "reason", None) if details else None,
        }


@dataclass
class SyncResult:
    seen: int = 0
    upserted: int = 0
    pages: int = 0
    # Достигнут MAX_PAGES, а ЮKassa ещё отдавала курсор: данные неполные.
    truncated: bool = False
    # id записанных строк: refresh_open_refunds пропускает их, чтобы не
    # перечитывать по одному то, что уже пришло списком в этом же прогоне.
    upserted_ids: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "seen": self.seen,
            "upserted": self.upserted,
            "pages": self.pages,
            "truncated": self.truncated,
        }


class FinanceSyncService:
    """Переносит финансовые поля ЮKassa в БД; повторный проход идемпотентен."""

    def __init__(self, pool: asyncpg.Pool, source: Optional[FinanceSource] = None):
        self.pool = pool
        self.source = source or YooKassaFinanceSource()

    async def run(
        self,
        start: datetime,
        end: datetime,
        *,
        payments: bool = True,
        refunds: bool = True,
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        if payments:
            result["payments"] = (await self.sync_payments(start, end, dry_run=dry_run)).as_dict()
        if refunds:
            listed = await self.sync_refunds(start, end, dry_run=dry_run)
            result["refunds"] = listed.as_dict()
            # Возврат, созданный до начала окна, мог поменять статус (pending → succeeded)
            # уже после того, как выпал из окна: перечитываем такие поштучно.
            # Только что полученные списком строки повторно не запрашиваем.
            result["open_refunds"] = (
                await self.refresh_open_refunds(dry_run=dry_run, exclude=listed.upserted_ids)
            ).as_dict()
        return result

    async def sync_payments(self, start: datetime, end: datetime, *, dry_run: bool = False) -> SyncResult:
        items, pages, truncated = await self._collect(self.source.list_payments, start, end)
        result = SyncResult(seen=len(items), pages=pages, truncated=truncated)
        if dry_run or not items:
            return result
        async with self.pool.acquire() as conn:
            # Отчёт строится по локальным succeeded-платежам: чужие/удалённые
            # платежи магазина в финансовые таблицы не попадают.
            known = await self._local_succeeded(conn, [item["id"] for item in items])
            rows = [self._payment_row(item) for item in items if item["id"] in known]
            await self._upsert_payments(conn, rows)
        result.upserted = len(rows)
        return result

    async def sync_refunds(self, start: datetime, end: datetime, *, dry_run: bool = False) -> SyncResult:
        items, pages, truncated = await self._collect(self.source.list_refunds, start, end)
        result = SyncResult(seen=len(items), pages=pages, truncated=truncated)
        if dry_run or not items:
            return result
        async with self.pool.acquire() as conn:
            known = await self._local_succeeded(conn, [item["payment_id"] for item in items])
            rows = [self._refund_row(item) for item in items if item["payment_id"] in known]
            await self._upsert_refunds(conn, rows)
        result.upserted = len(rows)
        result.upserted_ids = [row[0] for row in rows]
        return result

    async def refresh_open_refunds(
        self, *, dry_run: bool = False, exclude: Optional[List[str]] = None
    ) -> SyncResult:
        """Перечитывает возвраты в статусе ``pending``.

        Окно синхронизации скользит вперёд, поэтому ``pending``-возврат старше
        окна иначе навсегда остался бы ``pending`` и не попал в отчёт.
        ``canceled`` — терминальный статус, его не перезапрашиваем.

        Строки берутся в порядке давности синхронизации (``synced_at``), поэтому
        при большем числе pending-возвратов, чем ``OPEN_REFUNDS_LIMIT``, очередь
        не застревает на самых старых. Неудачная попытка тоже сдвигает
        ``synced_at``: иначе несколько возвратов с постоянной ошибкой навсегда
        заняли бы начало очереди. После ``MAX_CONSECUTIVE_ERRORS`` ошибок подряд
        проход прерывается: недоступная ЮKassa не должна занимать джобу на часы.
        Возврат, которого ЮKassa больше не отдаёт (404), помечается ``canceled``,
        чтобы не перезапрашивать его вечно.

        ``SyncResult.seen`` здесь — число фактических запросов, а не размер
        очереди: в dry-run запросов нет и ``seen`` равно длине очереди.

        ``exclude`` — id, которые уже получены списком в этом же прогоне: их
        не нужно запрашивать повторно.

        Ограничение: перечитываются только строки, уже лежащие в ``refunds``.
        Возврат, созданный до первой синхронизации (или до попадания в её окно)
        и всё ещё ``pending``, джоба не найдёт — историю закрывает
        ``scripts/backfill_finance.py``.
        """
        get_refund = getattr(self.source, "get_refund", None)
        if get_refund is None:
            return SyncResult()
        async with self.pool.acquire() as conn:
            ids = [
                row["id"]
                for row in await conn.fetch(
                    "SELECT id FROM refunds WHERE status = 'pending'"
                    " AND id <> ALL($2::text[])"
                    " ORDER BY synced_at, created_at LIMIT $1",
                    OPEN_REFUNDS_LIMIT,
                    exclude or [],
                )
            ]
        result = SyncResult()
        if dry_run or not ids:
            result.seen = len(ids)
            return result
        items: List[Dict[str, Any]] = []
        missing: List[str] = []
        failed: List[str] = []
        consecutive_errors = 0
        for refund_id in ids:
            result.seen += 1
            try:
                item = await get_refund(refund_id)
            except FinanceSourceError as e:
                failed.append(refund_id)
                consecutive_errors += 1
                logger.warning("finance: не удалось перечитать возврат", refund_id=refund_id, error=str(e))
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    logger.error("finance: ЮKassa недоступна, перечитывание возвратов прервано")
                    break
                continue
            consecutive_errors = 0
            if item is None:
                missing.append(refund_id)
            else:
                items.append(item)
        async with self.pool.acquire() as conn:
            await self._upsert_refunds(conn, [self._refund_row(item) for item in items])
            if failed:
                # Ставим в конец очереди и неудачные попытки, иначе строки с
                # постоянной ошибкой навсегда займут её начало.
                await conn.execute(
                    "UPDATE refunds SET synced_at = NOW() WHERE id = ANY($1::text[])", failed
                )
            if missing:
                await conn.execute(
                    "UPDATE refunds SET status = 'canceled',"
                    " cancellation_reason = COALESCE(cancellation_reason, 'not_found'),"
                    " synced_at = NOW() WHERE id = ANY($1::text[])",
                    missing,
                )
        result.upserted = len(items) + len(missing)
        return result

    @staticmethod
    async def _local_succeeded(conn: asyncpg.Connection, payment_ids: List[str]) -> set:
        if not payment_ids:
            return set()
        rows = await conn.fetch(
            "SELECT payment_id FROM payments WHERE payment_id = ANY($1::text[]) AND status = 'succeeded'",
            payment_ids,
        )
        return {row["payment_id"] for row in rows}

    @staticmethod
    def _payment_row(item: Dict[str, Any]) -> tuple:
        return (
            item["id"],
            item.get("income_amount"),
            item.get("fee"),
            item.get("refunded_amount"),
            item.get("payment_method"),
            item.get("captured_at"),
        )

    @staticmethod
    def _refund_row(item: Dict[str, Any]) -> tuple:
        return (
            item["id"],
            item["payment_id"],
            item["status"],
            item["amount"],
            item["created_at"],
            item.get("cancellation_reason"),
        )

    @staticmethod
    async def _upsert_payments(conn: asyncpg.Connection, rows: List[tuple]) -> None:
        if not rows:
            return
        await conn.executemany(
            """
            INSERT INTO payment_financials
                (payment_id, income_amount, fee, refunded_amount, payment_method, captured_at, synced_at)
            VALUES ($1, $2, $3, COALESCE($4, 0), $5, $6, NOW())
            ON CONFLICT (payment_id) DO UPDATE SET
                income_amount = EXCLUDED.income_amount,
                fee = EXCLUDED.fee,
                refunded_amount = EXCLUDED.refunded_amount,
                payment_method = EXCLUDED.payment_method,
                captured_at = EXCLUDED.captured_at,
                synced_at = NOW()
            """,
            rows,
        )

    @staticmethod
    async def _upsert_refunds(conn: asyncpg.Connection, rows: List[tuple]) -> None:
        if not rows:
            return
        await conn.executemany(
            """
            INSERT INTO refunds
                (id, payment_id, status, amount, created_at, cancellation_reason, synced_at)
            VALUES ($1, $2, $3, $4, $5, $6, NOW())
            ON CONFLICT (id) DO UPDATE SET
                payment_id = EXCLUDED.payment_id,
                status = EXCLUDED.status,
                amount = EXCLUDED.amount,
                created_at = EXCLUDED.created_at,
                cancellation_reason = EXCLUDED.cancellation_reason,
                synced_at = NOW()
            """,
            rows,
        )

    async def _collect(
        self, fetch_page: Any, start: datetime, end: datetime
    ) -> tuple[List[Dict[str, Any]], int, bool]:
        items: List[Dict[str, Any]] = []
        cursor: Optional[str] = None
        pages = 0
        while pages < MAX_PAGES:
            page = await fetch_page(start, end, cursor)
            items.extend(page.items)
            pages += 1
            cursor = page.next_cursor
            if not cursor:
                return items, pages, False
        logger.warning("finance: достигнут лимит страниц, данные неполные", pages=MAX_PAGES)
        return items, pages, True
