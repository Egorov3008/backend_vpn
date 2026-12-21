"""Разовый backfill финансовых полей ЮKassa: payment_financials и refunds.

Запускать внутри контейнера backend после деплоя и применения миграции
db/migrations/20261112_payment_financials.sql::

    # Сухой прогон — сколько записей вернёт ЮKassa, ничего не пишем
    docker compose exec backend python scripts/backfill_finance.py \
        --from 2025-11-01 --to 2026-11-12 --dry-run

    # Залить историю платежей и возвратов
    docker compose exec backend python scripts/backfill_finance.py \
        --from 2025-11-01 --to 2026-11-12

    # Только платежи (комиссия и зачисление) или только возвраты
    docker compose exec backend python scripts/backfill_finance.py --from 2026-01-01 --to 2026-11-12 --payments-only
    docker compose exec backend python scripts/backfill_finance.py --from 2026-01-01 --to 2026-11-12 --refunds-only

Окно — по captured_at для платежей и по created_at для возвратов, в часовом
поясе --tz (по умолчанию Europe/Moscow). Повторный запуск безопасен: upsert.

Любой проход (кроме --payments-only) дополнительно перечитывает до
OPEN_REFUNDS_LIMIT возвратов в статусе pending за любые периоды: их статус мог
смениться уже после выхода из окна синхронизации. Поэтому узкое окно не
гарантирует минимум запросов к ЮKassa; с --dry-run перечитывание идёт без записи.

Коды возврата: 0 — успех; 1 — окно залито не полностью (MAX_PAGES, повторите);
2 — ошибка аргументов или не заданы креды ЮKassa; 3 — ЮKassa недоступна.
"""

import argparse
import asyncio
import json
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# /app (backend root) в sys.path, чтобы импорты `config`, `services` работали
# при запуске `python scripts/backfill_finance.py` из cwd=/app.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from database.base import create_db_pool  # noqa: E402
from logger import setup_logging  # noqa: E402
from services.finance.sync import FinanceSourceError, FinanceSyncService, YooKassaFinanceSource  # noqa: E402


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"ожидается ГГГГ-ММ-ДД, получено {raw!r}") from e


def _parse_tz(raw: str) -> ZoneInfo:
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError) as e:
        raise argparse.ArgumentTypeError(f"неизвестный часовой пояс {raw!r}") from e


def _exit_code(report: dict) -> int:
    """1 — достигнут MAX_PAGES в какой-то секции, окно залито не полностью."""
    return 1 if any(section.get("truncated") for section in report.values() if isinstance(section, dict)) else 0


async def _run(args: argparse.Namespace) -> int:
    setup_logging(
        log_level=settings.log_level,
        log_file=settings.log_file or None,
        log_format=settings.log_format,
    )

    zone = args.tz
    start = datetime.combine(args.date_from, time.min, tzinfo=zone)
    end = datetime.combine(args.date_to + timedelta(days=1), time.min, tzinfo=zone)

    source = YooKassaFinanceSource()
    if not source.configured:
        print("YOOKASSA_SHOP_ID / YOOKASSA_SECRET_KEY не заданы — нечего синхронизировать", file=sys.stderr)
        return 2

    pool = await create_db_pool()
    try:
        service = FinanceSyncService(pool, source=source)
        try:
            report = await service.run(
                start,
                end,
                payments=not args.refunds_only,
                refunds=not args.payments_only,
                dry_run=args.dry_run,
            )
        except FinanceSourceError as e:
            print(f"ЮKassa недоступна: {e}", file=sys.stderr)
            return 3
    finally:
        await pool.close()

    report = {"from": start.isoformat(), "to": end.isoformat(), "dry_run": args.dry_run, **report}
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    # Ненулевой код, если окно залито не полностью — это видно в CI/ручном запуске.
    return _exit_code(report)


def main() -> int:
    p = argparse.ArgumentParser(description="Backfill payment_financials/refunds from YooKassa.")
    p.add_argument(
        "--from", dest="date_from", required=True, type=_parse_date, help="Первый день окна, ГГГГ-ММ-ДД."
    )
    p.add_argument(
        "--to", dest="date_to", required=True, type=_parse_date, help="Последний день окна включительно, ГГГГ-ММ-ДД."
    )
    p.add_argument(
        "--tz",
        type=_parse_tz,
        default=ZoneInfo("Europe/Moscow"),
        help="Часовой пояс границ окна (по умолчанию Europe/Moscow).",
    )
    p.add_argument("--payments-only", action="store_true", help="Только платежи.")
    p.add_argument("--refunds-only", action="store_true", help="Только возвраты.")
    p.add_argument("--dry-run", action="store_true", help="Ничего не писать в БД, только отчёт.")
    args = p.parse_args()
    if args.payments_only and args.refunds_only:
        p.error("--payments-only и --refunds-only взаимоисключающие")
    if args.date_to < args.date_from:
        p.error("--from не может быть позже --to")
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
