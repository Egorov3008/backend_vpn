"""scripts/backfill_finance.py: код возврата при неполном окне и разбор аргументов."""
import importlib.util
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def backfill():
    spec = importlib.util.spec_from_file_location(
        "backfill_finance", ROOT / "scripts" / "backfill_finance.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_truncated_window_exits_non_zero(backfill):
    report = {"payments": {"truncated": False}, "refunds": {"truncated": True}}

    assert backfill._exit_code(report) == 1


def test_complete_window_exits_zero(backfill):
    report = {"from": "2026-01-01", "payments": {"truncated": False}, "refunds": {"truncated": False}}

    assert backfill._exit_code(report) == 0


def test_mutually_exclusive_flags_are_rejected(backfill, monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        ["backfill_finance.py", "--from", "2026-01-01", "--to", "2026-01-02", "--payments-only", "--refunds-only"],
    )

    with pytest.raises(SystemExit):
        backfill.main()


@pytest.mark.parametrize(
    "argv",
    [
        ["--from", "2026-01-02", "--to", "2026-01-01"],  # --from позже --to
        ["--from", "01.01.2026", "--to", "2026-01-02"],  # неверный формат даты
        ["--from", "2026-01-01", "--to", "2026-01-02", "--tz", "Nowhere/City"],
    ],
)
def test_bad_arguments_are_rejected(backfill, monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["backfill_finance.py", *argv])

    with pytest.raises(SystemExit):
        backfill.main()


def _args(backfill, **overrides):
    import argparse
    from datetime import date
    from zoneinfo import ZoneInfo

    args = argparse.Namespace(
        date_from=date(2026, 1, 1),
        date_to=date(2026, 1, 31),
        tz=ZoneInfo("UTC"),
        payments_only=False,
        refunds_only=False,
        dry_run=False,
    )
    for key, value in overrides.items():
        setattr(args, key, value)
    return args


@pytest.fixture
def fake_backfill_io(backfill, monkeypatch):
    """Подменяет пул, источник и сервис: до реальной БД и ЮKassa дело не доходит."""

    class _Pool:
        async def close(self):
            pass

    state = {"raise": None, "configured": True, "window": None}

    class _Service:
        def __init__(self, pool, source=None):
            pass

        async def run(self, start, end, **kwargs):
            state["window"] = (start, end, kwargs)
            if state["raise"] is not None:
                raise state["raise"]
            return {"payments": {"truncated": False}}

    class _Source:
        @property
        def configured(self):
            return state["configured"]

    async def _create_pool():
        return _Pool()

    monkeypatch.setattr(backfill, "setup_logging", lambda **kwargs: None)
    monkeypatch.setattr(backfill, "create_db_pool", _create_pool)
    monkeypatch.setattr(backfill, "YooKassaFinanceSource", _Source)
    monkeypatch.setattr(backfill, "FinanceSyncService", _Service)
    return state


async def test_source_failure_exits_with_3(backfill, fake_backfill_io):
    fake_backfill_io["raise"] = backfill.FinanceSourceError("ЮKassa недоступна")

    assert await backfill._run(_args(backfill)) == 3


async def test_missing_credentials_exit_with_2(backfill, fake_backfill_io):
    fake_backfill_io["configured"] = False

    assert await backfill._run(_args(backfill)) == 2


async def test_window_is_inclusive_of_the_last_day(backfill, fake_backfill_io):
    assert await backfill._run(_args(backfill)) == 0

    start, end, _ = fake_backfill_io["window"]
    assert start.isoformat() == "2026-01-01T00:00:00+00:00"
    assert end.isoformat() == "2026-02-01T00:00:00+00:00"  # --to включительно


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"refunds_only": True}, {"payments": False, "refunds": True, "dry_run": False}),
        ({"payments_only": True}, {"payments": True, "refunds": False, "dry_run": False}),
        ({"dry_run": True}, {"payments": True, "refunds": True, "dry_run": True}),
    ],
)
async def test_flags_are_forwarded_to_the_service(backfill, fake_backfill_io, flags, expected):
    assert await backfill._run(_args(backfill, **flags)) == 0

    _, _, kwargs = fake_backfill_io["window"]
    assert kwargs == expected
