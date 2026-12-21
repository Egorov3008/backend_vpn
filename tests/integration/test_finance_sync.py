"""Синхронизация финансовых полей ЮKassa (services/finance/sync.py) через заглушку.

Платёж создаётся обычным путём (POST /payments/create → заглушка ЮKassa), затем
заглушка сообщает статус succeeded и финансовые поля. Синхронизация должна
перенести их в payment_financials/refunds, соблюдая окно и идемпотентность.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from services.finance.sync import FinanceSourceError, FinanceSyncService
from tests.integration.conftest import STANDARD_TARIFF_ID
from tests.integration.helpers import register_user


async def _succeeded_invoice(backend, tg_id: int = 3001) -> str:
    await register_user(backend, tg_id)
    resp = await backend.client.post(
        "/api/v1/payments/create", json={"tg_id": tg_id, "tariff_id": STANDARD_TARIFF_ID}
    )
    assert resp.status_code == 200, resp.text
    payment_id = resp.json()["payment_id"]
    backend.fakes.set_payment_status(payment_id, "succeeded")
    # Синхронизация берёт только локально успешные платежи; вебхук здесь не гоняем.
    await backend.pool.execute(
        "UPDATE payments SET status = 'succeeded', succeeded_at = NOW() WHERE payment_id = $1", payment_id
    )
    return payment_id


async def test_payments_and_refunds_are_synced_into_db(backend):
    payment_id = await _succeeded_invoice(backend)
    backend.fakes.add_payment_financials(payment_id, income_amount=190.0, payment_method="bank_card")
    refund = backend.fakes.add_refund(payment_id, 25.0, cancellation_reason="client_request")

    now = datetime.now(timezone.utc)
    result = await FinanceSyncService(backend.pool).run(now - timedelta(hours=1), now + timedelta(hours=1))

    assert result["payments"]["seen"] == 1 and result["payments"]["upserted"] == 1
    assert result["refunds"]["seen"] == 1 and result["refunds"]["upserted"] == 1

    financials = await backend.pool.fetchrow(
        "SELECT * FROM payment_financials WHERE payment_id = $1", payment_id
    )
    assert float(financials["income_amount"]) == 190.0
    assert float(financials["fee"]) == 9.0
    assert financials["payment_method"] == "bank_card"
    assert financials["captured_at"] is not None

    row = await backend.pool.fetchrow("SELECT * FROM refunds WHERE id = $1", refund["id"])
    assert row["payment_id"] == payment_id
    assert row["status"] == "succeeded"
    assert float(row["amount"]) == 25.0
    assert row["cancellation_reason"] == "client_request"


async def test_repeated_sync_updates_rows_without_duplicates(backend):
    payment_id = await _succeeded_invoice(backend)
    backend.fakes.add_payment_financials(payment_id, income_amount=190.0, payment_method="bank_card")
    backend.fakes.add_refund(payment_id, 25.0)

    now = datetime.now(timezone.utc)
    service = FinanceSyncService(backend.pool)
    window = (now - timedelta(hours=1), now + timedelta(hours=1))
    await service.run(*window)
    # ЮKassa досчитала возврат и уточнила комиссию — повторный проход обновляет строки.
    backend.fakes.add_payment_financials(payment_id, income_amount=185.0, refunded_amount=25.0)
    result = await service.run(*window)

    assert result["payments"]["upserted"] == 1
    assert await backend.pool.fetchval("SELECT count(*) FROM payment_financials") == 1
    assert await backend.pool.fetchval("SELECT count(*) FROM refunds") == 1
    assert float(
        await backend.pool.fetchval("SELECT income_amount FROM payment_financials WHERE payment_id = $1", payment_id)
    ) == 185.0
    assert float(
        await backend.pool.fetchval("SELECT refunded_amount FROM payment_financials WHERE payment_id = $1", payment_id)
    ) == 25.0


async def test_sync_respects_captured_at_window(backend):
    payment_id = await _succeeded_invoice(backend)
    backend.fakes.add_payment_financials(payment_id, income_amount=190.0)

    now = datetime.now(timezone.utc)
    # Окно целиком до оплаты: платёж в него не попадает.
    result = await FinanceSyncService(backend.pool).run(
        now - timedelta(days=2), now - timedelta(days=1)
    )

    assert result["payments"]["seen"] == 0
    assert await backend.pool.fetchval("SELECT count(*) FROM payment_financials") == 0


async def test_dry_run_writes_nothing(backend):
    payment_id = await _succeeded_invoice(backend)
    backend.fakes.add_payment_financials(payment_id, income_amount=190.0)

    now = datetime.now(timezone.utc)
    result = await FinanceSyncService(backend.pool).run(
        now - timedelta(hours=1), now + timedelta(hours=1), dry_run=True
    )

    assert result["payments"]["seen"] == 1
    assert result["payments"]["upserted"] == 0
    assert await backend.pool.fetchval("SELECT count(*) FROM payment_financials") == 0


async def test_yookassa_payment_unknown_locally_is_ignored(backend):
    """Чужой платёж магазина и его возврат не попадают в отчётные таблицы."""
    foreign = backend.fakes.add_foreign_payment(amount=500, income_amount=480, payment_method="bank_card")
    backend.fakes.add_refund(foreign["id"], 100.0)

    now = datetime.now(timezone.utc)
    result = await FinanceSyncService(backend.pool).run(now - timedelta(hours=1), now + timedelta(hours=1))

    assert result["payments"]["seen"] == 1 and result["payments"]["upserted"] == 0
    assert result["refunds"]["seen"] == 1 and result["refunds"]["upserted"] == 0
    assert await backend.pool.fetchval("SELECT count(*) FROM payment_financials") == 0
    assert await backend.pool.fetchval("SELECT count(*) FROM refunds") == 0


async def test_open_refund_status_change_after_window_is_picked_up(backend):
    """Возврат, выпавший из окна, всё равно догоняется: pending → succeeded."""
    payment_id = await _succeeded_invoice(backend)
    refund = backend.fakes.add_refund(payment_id, 25.0, status="pending")

    now = datetime.now(timezone.utc)
    service = FinanceSyncService(backend.pool)
    await service.run(now - timedelta(hours=1), now + timedelta(hours=1), payments=False)
    assert await backend.pool.fetchval("SELECT status FROM refunds WHERE id = $1", refund["id"]) == "pending"

    backend.fakes.set_refund_status(refund["id"], "succeeded")
    # Окно уже не содержит дату возврата: догоняет только перечитывание «открытых».
    result = await service.run(now - timedelta(days=30), now - timedelta(days=29), payments=False)

    assert result["refunds"]["seen"] == 0
    assert result["open_refunds"]["upserted"] == 1
    assert await backend.pool.fetchval("SELECT status FROM refunds WHERE id = $1", refund["id"]) == "succeeded"


class _RecordingRefundSource:
    """Источник, который запоминает, какие возвраты у него перезапрашивали."""

    configured = True

    def __init__(self, payment_id: str) -> None:
        self.payment_id = payment_id
        self.requested: list[str] = []

    async def get_refund(self, refund_id: str) -> dict:
        self.requested.append(refund_id)
        return {
            "id": refund_id,
            "payment_id": self.payment_id,
            "status": "succeeded",
            "amount": Decimal("25.00"),
            "created_at": datetime.now(timezone.utc),
            "cancellation_reason": None,
        }


async def test_only_pending_refunds_are_refreshed(backend):
    """Отменённый возврат терминален: его не перезапрашиваем, pending — догоняем."""
    payment_id = await _succeeded_invoice(backend)
    now = datetime.now(timezone.utc)
    await backend.pool.execute(
        "INSERT INTO refunds (id, payment_id, status, amount, created_at) VALUES"
        " ('ref-pending', $1, 'pending', 25, $2), ('ref-canceled', $1, 'canceled', 10, $2)",
        payment_id,
        now,
    )
    source = _RecordingRefundSource(payment_id)

    result = await FinanceSyncService(backend.pool, source=source).refresh_open_refunds()

    assert source.requested == ["ref-pending"]
    assert result.seen == 1 and result.upserted == 1
    statuses = {row["id"]: row["status"] for row in await backend.pool.fetch("SELECT id, status FROM refunds")}
    assert statuses == {"ref-pending": "succeeded", "ref-canceled": "canceled"}


async def test_refund_missing_in_yookassa_is_marked_canceled(backend):
    """404 на GET /v3/refunds/{id} — терминальная ошибка, строку больше не дёргаем."""
    payment_id = await _succeeded_invoice(backend)
    await backend.pool.execute(
        "INSERT INTO refunds (id, payment_id, status, amount, created_at)"
        " VALUES ('ref-ghost', $1, 'pending', 10, NOW())",
        payment_id,
    )

    result = await FinanceSyncService(backend.pool).refresh_open_refunds()

    assert result.seen == 1 and result.upserted == 1
    row = await backend.pool.fetchrow(
        "SELECT status, cancellation_reason FROM refunds WHERE id = 'ref-ghost'"
    )
    assert row["status"] == "canceled" and row["cancellation_reason"] == "not_found"


class _SelectiveSource:
    """Возвращает данные по всем возвратам, кроме перечисленных «сломанных»."""

    configured = True

    def __init__(self, failing: set[str], payment_id: str) -> None:
        self.failing = failing
        self.payment_id = payment_id
        self.calls: list[str] = []

    async def get_refund(self, refund_id: str) -> dict:
        self.calls.append(refund_id)
        if refund_id in self.failing:
            raise FinanceSourceError("ЮKassa: временная ошибка")
        return {
            "id": refund_id,
            "payment_id": self.payment_id,
            "status": "succeeded",
            "amount": Decimal("10.00"),
            "created_at": datetime(2026, 1, 4, tzinfo=timezone.utc),
            "cancellation_reason": None,
        }


async def test_persistent_errors_do_not_starve_later_pending_refunds(backend):
    """Три «вечно падающих» возврата не должны навсегда закрыть очередь."""
    payment_id = await _succeeded_invoice(backend)
    for day in (1, 2, 3, 4):
        await backend.pool.execute(
            "INSERT INTO refunds (id, payment_id, status, amount, created_at, synced_at)"
            " VALUES ($1, $2, 'pending', 10, NOW(), $3)",
            f"ref-{day}",
            payment_id,
            datetime(2026, 1, day, tzinfo=timezone.utc),
        )
    source = _SelectiveSource({"ref-1", "ref-2", "ref-3"}, payment_id)
    service = FinanceSyncService(backend.pool, source=source)

    first = await service.refresh_open_refunds()

    assert source.calls == ["ref-1", "ref-2", "ref-3"]
    assert first.upserted == 0

    source.calls.clear()
    second = await service.refresh_open_refunds()

    # Неудачные попытки ушли в конец очереди — здоровый возврат наконец перечитан.
    assert source.calls[0] == "ref-4"
    assert second.upserted == 1
    assert await backend.pool.fetchval("SELECT status FROM refunds WHERE id = 'ref-4'") == "succeeded"
    # Проблемные строки остались pending и будут повторены в следующий раз.
    assert await backend.pool.fetchval("SELECT status FROM refunds WHERE id = 'ref-1'") == "pending"


async def test_pagination_walks_all_pages_through_the_real_sdk(backend):
    """Больше 100 платежей: курсор next_cursor реально доходит до последней страницы."""
    for _ in range(101):
        backend.fakes.add_foreign_payment(amount=1.0, income_amount=0.9, payment_method="bank_card")

    now = datetime.now(timezone.utc)
    # Источник по умолчанию — настоящий YooKassaFinanceSource поверх SDK,
    # api_url которого указывает на заглушку.
    result = await FinanceSyncService(backend.pool).run(
        now - timedelta(hours=1), now + timedelta(hours=1), refunds=False
    )

    assert result["payments"]["seen"] == 101
    assert result["payments"]["pages"] == 2
    assert result["payments"]["truncated"] is False
