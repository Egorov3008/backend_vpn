"""FinanceSyncService: обход страниц и повтор запроса к ЮKassa при 429."""
import pytest
from yookassa.domain.exceptions import TooManyRequestsError

from services.finance.sync import FinanceSourceError, FinanceSyncService, Page, YooKassaFinanceSource


class _Conn:
    def __init__(self) -> None:
        self.rows: list[tuple] = []
        self.executed: list[tuple] = []

    async def executemany(self, sql: str, rows) -> None:
        self.rows.extend(rows)

    async def execute(self, sql: str, *args) -> None:
        self.executed.append((sql, args))

    async def fetch(self, sql: str, arg):
        # Имитация выборки локальных succeeded-платежей: всё, что спросили, известно.
        return [{"payment_id": pid, "id": pid} for pid in arg if isinstance(arg, (list, tuple))]


class _Acquire:
    def __init__(self, conn: _Conn) -> None:
        self._conn = conn

    async def __aenter__(self) -> _Conn:
        return self._conn

    async def __aexit__(self, *exc) -> bool:
        return False


class _Pool:
    def __init__(self) -> None:
        self.conn = _Conn()

    def acquire(self) -> _Acquire:
        return _Acquire(self.conn)


class _PagedSource:
    """Источник, который отдаёт заранее заданные страницы и помнит запрошенные курсоры."""
    configured = True

    def __init__(self, pages: list[Page]) -> None:
        self.pages = pages
        self.cursors: list = []

    async def list_payments(self, start, end, cursor):
        self.cursors.append(cursor)
        return self.pages[len(self.cursors) - 1]

    async def list_refunds(self, start, end, cursor):
        return Page()


class _InfiniteSource:
    """Всегда отдаёт следующую страницу — проверка предохранителя MAX_PAGES."""
    configured = True

    def __init__(self) -> None:
        self.calls = 0

    async def list_payments(self, start, end, cursor):
        self.calls += 1
        return Page(items=[_payment(f"p{self.calls}")], next_cursor=f"c{self.calls}")

    async def list_refunds(self, start, end, cursor):
        return Page()


def _payment(payment_id: str, amount: float = 199.0, income: float = 190.0) -> dict:
    from datetime import datetime, timezone

    return {
        "id": payment_id,
        "amount": amount,
        "income_amount": income,
        "fee": round(amount - income, 2),
        "refunded_amount": 0.0,
        "payment_method": "bank_card",
        "captured_at": datetime(2026, 10, 5, tzinfo=timezone.utc),
    }


async def test_walks_every_page_until_cursor_is_gone():
    source = _PagedSource(
        [
            Page(items=[_payment("p1"), _payment("p2")], next_cursor="c2"),
            Page(items=[_payment("p3")], next_cursor=None),
        ]
    )
    pool = _Pool()

    result = await FinanceSyncService(pool, source=source).sync_payments(None, None)

    assert result.seen == 3 and result.upserted == 3 and result.pages == 2
    assert source.cursors == [None, "c2"]
    assert [row[0] for row in pool.conn.rows] == ["p1", "p2", "p3"]


async def test_retries_429_and_then_succeeds():
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TooManyRequestsError(
                {"type": "error", "code": "too_many_requests", "retry_after": 0}
            )
        return "ok"

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    assert await source._request(flaky) == "ok"
    assert calls == 2


async def test_gives_up_after_max_attempts():
    def always_429():
        raise TooManyRequestsError({"type": "error", "code": "too_many_requests", "retry_after": 0})

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    with pytest.raises(FinanceSourceError):
        await source._request(always_429)


async def test_api_error_is_wrapped():
    from yookassa.domain.exceptions import ApiError

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    with pytest.raises(FinanceSourceError):
        await source._request(lambda: (_ for _ in ()).throw(ApiError({"type": "error", "code": "boom"})))


async def test_retries_temporary_500_then_succeeds(monkeypatch):
    from yookassa.domain.exceptions import InternalServerError

    from services.finance import sync as sync_module

    monkeypatch.setattr(sync_module, "BASE_RETRY_DELAY_SECONDS", 0)
    calls = 0

    def flaky():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise InternalServerError({"type": "error", "code": "internal_server_error"})
        return "ok"

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    assert await source._request(flaky) == "ok"
    assert calls == 2


async def test_retries_temporary_202_then_succeeds(monkeypatch):
    from yookassa.domain.exceptions import ResponseProcessingError

    from services.finance import sync as sync_module

    monkeypatch.setattr(sync_module, "BASE_RETRY_DELAY_SECONDS", 0)
    calls = 0

    def not_ready_yet():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ResponseProcessingError({"type": "error", "code": "processing"})
        return "ok"

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    assert await source._request(not_ready_yet) == "ok"
    assert calls == 2


async def test_retries_network_error_then_succeeds(monkeypatch):
    from services.finance import sync as sync_module

    monkeypatch.setattr(sync_module, "BASE_RETRY_DELAY_SECONDS", 0)
    calls = 0

    def flaky_network():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("connection reset")
        return "ok"

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    assert await source._request(flaky_network) == "ok"
    assert calls == 2


async def test_network_failure_through_real_sdk_is_retried(monkeypatch):
    """Настоящий SDK на сетевой ошибке падает в AttributeError — повторы всё равно должны работать."""
    import asyncio
    from datetime import datetime, timezone

    import yookassa

    from services.finance import sync as sync_module

    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(sync_module, "BASE_RETRY_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    # Закрытый порт: соединение отклоняется сразу, без сети и таймаутов.
    monkeypatch.setattr(yookassa.Configuration, "api_url", "http://127.0.0.1:1/v3")
    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    with pytest.raises(FinanceSourceError):
        await source.list_payments(
            datetime(2026, 10, 1, tzinfo=timezone.utc),
            datetime(2026, 10, 2, tzinfo=timezone.utc),
            None,
        )

    # Пауза между попытками — значит, цикл повторов действительно отработал.
    assert len(waits) == sync_module.MAX_ATTEMPTS - 1


async def test_client_error_is_not_retried():
    from yookassa.domain.exceptions import BadRequestError

    calls = 0

    def bad_request():
        nonlocal calls
        calls += 1
        raise BadRequestError({"type": "error", "code": "invalid_request"})

    source = YooKassaFinanceSource(shop_id="shop", secret_key="secret")

    with pytest.raises(FinanceSourceError):
        await source._request(bad_request)
    assert calls == 1


async def test_page_cap_reports_truncation(monkeypatch):
    """Достигли MAX_PAGES, а курсор остался: результат помечается неполным."""
    from services.finance import sync as sync_module

    monkeypatch.setattr(sync_module, "MAX_PAGES", 2)
    pool = _Pool()

    result = await FinanceSyncService(pool, source=_InfiniteSource()).sync_payments(None, None)

    assert result.truncated is True
    assert result.pages == 2
    assert [row[0] for row in pool.conn.rows] == ["p1", "p2"]


async def test_only_locally_known_succeeded_payments_are_stored():
    class _PartlyKnownConn(_Conn):
        async def fetch(self, sql: str, arg):
            return [{"payment_id": "p1", "id": "p1"}]

    class _PartlyKnownPool(_Pool):
        def __init__(self) -> None:
            self.conn = _PartlyKnownConn()

    source = _PagedSource([Page(items=[_payment("p1"), _payment("p2")])])
    pool = _PartlyKnownPool()

    result = await FinanceSyncService(pool, source=source).sync_payments(None, None)

    assert result.seen == 2 and result.upserted == 1
    assert [row[0] for row in pool.conn.rows] == ["p1"]


class _PagedRefundSource:
    """Источник возвратов с несколькими страницами."""

    configured = True

    def __init__(self, pages: list[Page]) -> None:
        self.pages = pages
        self.cursors: list = []

    async def list_payments(self, start, end, cursor):
        return Page()

    async def list_refunds(self, start, end, cursor):
        self.cursors.append(cursor)
        return self.pages[len(self.cursors) - 1]


def _refund(refund_id: str, payment_id: str = "p1") -> dict:
    from datetime import datetime, timezone

    return {
        "id": refund_id,
        "payment_id": payment_id,
        "status": "succeeded",
        "amount": 25.0,
        "created_at": datetime(2026, 10, 5, tzinfo=timezone.utc),
        "cancellation_reason": None,
    }


async def test_refund_pages_are_walked_with_cursor():
    source = _PagedRefundSource(
        [
            Page(items=[_refund("r1"), _refund("r2")], next_cursor="c2"),
            Page(items=[_refund("r3")], next_cursor=None),
        ]
    )
    pool = _Pool()

    result = await FinanceSyncService(pool, source=source).sync_refunds(None, None)

    assert result.seen == 3 and result.upserted == 3 and result.pages == 2
    assert source.cursors == [None, "c2"]
    assert [row[0] for row in pool.conn.rows] == ["r1", "r2", "r3"]


async def test_open_refund_refresh_stops_after_consecutive_errors():
    """Недоступная ЮKassa: проход прерывается, а не дёргает все строки подряд."""

    class _FivePending(_Conn):
        async def fetch(self, sql: str, *args):
            return [{"id": f"ref-{i}"} for i in range(5)]

    class _FailingSource:
        configured = True

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def get_refund(self, refund_id: str):
            self.calls.append(refund_id)
            raise FinanceSourceError("ЮKassa недоступна")

    pool = _Pool()
    pool.conn = _FivePending()
    source = _FailingSource()

    result = await FinanceSyncService(pool, source=source).refresh_open_refunds()

    # seen — число фактических запросов, а не размер очереди.
    assert result.seen == 3 and result.upserted == 0
    assert len(source.calls) == 3  # MAX_CONSECUTIVE_ERRORS


async def test_refunds_disabled_skips_open_refund_refresh():
    class _RecordingSource(_PagedSource):
        def __init__(self) -> None:
            super().__init__([Page()])
            self.refresh_calls = 0

        async def get_refund(self, refund_id):
            self.refresh_calls += 1
            return None

    source = _RecordingSource()

    result = await FinanceSyncService(_Pool(), source=source).run(None, None, refunds=False)

    assert set(result) == {"payments"}
    assert source.refresh_calls == 0


class _PendingPool:
    """Пул с очередью pending-возвратов: отвечает на оба вида запросов сервиса."""

    def __init__(self, pending: list[str]) -> None:
        self.pending = pending
        self.rows: list[tuple] = []
        self._conn = self

    def acquire(self):
        pool = self

        class _Ctx:
            async def __aenter__(self):
                return pool

            async def __aexit__(self, *exc) -> bool:
                return False

        return _Ctx()

    async def fetch(self, sql: str, *args):
        if "FROM refunds" in sql:
            limit, exclude = args
            excluded = set(exclude or [])
            return [{"id": i} for i in self.pending if i not in excluded][:limit]
        return [{"payment_id": pid, "id": pid} for pid in args[0]]

    async def executemany(self, sql: str, rows) -> None:
        self.rows.extend(rows)

    async def execute(self, sql: str, *args) -> None:
        pass


async def test_refund_just_listed_in_window_is_not_requested_again():
    """Возврат, полученный списком, не перечитывается поштучно в том же прогоне."""

    class _Source:
        configured = True

        def __init__(self) -> None:
            self.calls: list[str] = []

        async def list_payments(self, start, end, cursor):
            return Page()

        async def list_refunds(self, start, end, cursor):
            # В списке — r1; r2 старее окна и известен только локально.
            return Page(items=[_refund("r1")]) if cursor is None else Page()

        async def get_refund(self, refund_id):
            self.calls.append(refund_id)
            return _refund(refund_id)

    source = _Source()
    pool = _PendingPool(["r1", "r2"])

    result = await FinanceSyncService(pool, source=source).run(None, None, payments=False)

    assert source.calls == ["r2"]
    assert result["refunds"]["upserted"] == 1
    assert result["open_refunds"]["seen"] == 1
    assert [row[0] for row in pool.rows] == ["r1", "r2"]
